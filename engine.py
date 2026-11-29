"""Local filesystem inventory and content comparison."""

import ctypes as ct
import hashlib
import json
import os
import queue
import sqlite3
import stat
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes as wt
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

try:
    from blake3 import blake3 as _blake3
except ImportError:
    _blake3 = None

import cleaners
import native_scanner
import ntfs
import verdict
from i18n import t

GIB = 1024 ** 3
DAY = 86400
REPARSE = 0x400
OFFLINE_OR_RECALL = 0x1000 | 0x40000 | 0x400000
SAMPLE = 256 * 1024
BLOCK = 4 * 1024 * 1024
SCHEMA_VERSION = 6
LEGACY_SCHEMA = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY, path TEXT, folder TEXT, name TEXT, ext TEXT,
    kind TEXT, what TEXT, advice TEXT, reason TEXT, size INTEGER, mtime INTEGER, ctime INTEGER
);
CREATE TABLE folders (path TEXT PRIMARY KEY, parent TEXT, size INTEGER, count INTEGER);
CREATE TABLE issues (id INTEGER PRIMARY KEY, path TEXT, reason TEXT);
CREATE TABLE duplicates (id INTEGER PRIMARY KEY, digest TEXT, reclaim INTEGER, links INTEGER);
CREATE TABLE growth (id INTEGER PRIMARY KEY, previous INTEGER, delta INTEGER, change TEXT);
CREATE TABLE plan (rank INTEGER PRIMARY KEY, id INTEGER UNIQUE, estimate INTEGER, action TEXT, keep TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS files_path ON files(path);
CREATE INDEX IF NOT EXISTS files_size ON files(size DESC);
CREATE INDEX IF NOT EXISTS files_advice ON files(advice);
CREATE INDEX IF NOT EXISTS folders_parent ON folders(parent, size DESC);
CREATE INDEX IF NOT EXISTS duplicates_digest ON duplicates(digest);
"""
TABLES_SCHEMA = """
CREATE TABLE strings (id INTEGER PRIMARY KEY, val TEXT UNIQUE NOT NULL);
CREATE TABLE folders_raw (id INTEGER PRIMARY KEY, path TEXT NOT NULL, parent_id INTEGER, size INTEGER NOT NULL, count INTEGER NOT NULL);
CREATE TABLE files_raw (
    id INTEGER PRIMARY KEY, folder_id INTEGER NOT NULL, name TEXT NOT NULL, ext TEXT NOT NULL,
    kind TEXT NOT NULL, what_id INTEGER NOT NULL, advice TEXT NOT NULL, reason_id INTEGER NOT NULL,
    size INTEGER NOT NULL, mtime INTEGER NOT NULL, ctime INTEGER NOT NULL,
    block INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE issues (id INTEGER PRIMARY KEY, path TEXT, reason TEXT, block INTEGER NOT NULL DEFAULT -1);
CREATE TABLE duplicates (id INTEGER PRIMARY KEY, digest TEXT, reclaim INTEGER, links INTEGER);
CREATE TABLE growth (id INTEGER PRIMARY KEY, previous INTEGER, delta INTEGER, change TEXT);
CREATE TABLE plan (rank INTEGER PRIMARY KEY, id INTEGER UNIQUE, estimate INTEGER, action TEXT, keep TEXT);
CREATE VIEW folders AS
SELECT f.path, p.path AS parent, f.size, f.count
FROM folders_raw f LEFT JOIN folders_raw p ON p.id = f.parent_id;
CREATE VIEW files AS
SELECT r.id,
       CASE WHEN substr(d.path, -1) IN ('\\', '/') THEN d.path || r.name ELSE d.path || '\\' || r.name END AS path,
       d.path AS folder,
       r.name, r.ext, r.kind,
       sw.val AS what,
       r.advice,
       sr.val AS reason,
       r.size, r.mtime, r.ctime
FROM files_raw r
LEFT JOIN folders_raw d ON d.id = r.folder_id
LEFT JOIN strings sw ON sw.id = r.what_id
LEFT JOIN strings sr ON sr.id = r.reason_id;
"""
INDEXES_SCHEMA = """
CREATE UNIQUE INDEX IF NOT EXISTS folders_path ON folders_raw(path);
CREATE INDEX IF NOT EXISTS folders_parent ON folders_raw(parent_id, size DESC);
CREATE INDEX IF NOT EXISTS files_folder ON files_raw(folder_id);
CREATE INDEX IF NOT EXISTS files_size ON files_raw(size DESC);
CREATE INDEX IF NOT EXISTS files_advice ON files_raw(advice);
CREATE INDEX IF NOT EXISTS duplicates_digest ON duplicates(digest);
"""
SCHEMA = TABLES_SCHEMA + INDEXES_SCHEMA


def is_normalized(connection):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='files_raw'"
    ).fetchone() is not None

RECYCLABLE = (verdict.GREEN, verdict.AMBER, '可刪除', '看情況')
normal = verdict.normal


def growth_label(value):
    mapping = {'new': 'engine.growth.new', 'grown': 'engine.growth.grown', 'shrunk': 'engine.growth.shrunk',
               '新出現': 'engine.growth.new', '變大': 'engine.growth.grown', '變小': 'engine.growth.shrunk'}
    key = mapping.get(value)
    return t(key) if key else value


def plan_action_label(value):
    mapping = {'deletable': 'engine.plan.deletable', 'duplicate': 'engine.plan.duplicate',
               '可刪除': 'engine.plan.deletable', '重複副本': 'engine.plan.duplicate'}
    key = mapping.get(value)
    return t(key) if key else value


def within(path, root):
    return verdict.within(path, root)


class Policy(verdict.Judge):
    """Scan-time classifier: what a file is and whether it can be deleted."""

    def classify(self, path, meta, folder=None, name=None, ext=None, *, lower=None, info=None):
        kind, what, advice, reason = self.judge(path, meta, folder, name, ext, lower=lower, info=info)
        return kind, advice, reason, what


def link_reason(path, meta):
    """Explain why a link or cloud placeholder is skipped, naming the link target."""
    attrs = getattr(meta, 'st_file_attributes', 0)
    if attrs & REPARSE:
        try:
            target = os.readlink(path).removeprefix('\\\\?\\')
        except (OSError, ValueError):
            target = None
        kind = t('engine.link.dir') if stat.S_ISDIR(meta.st_mode) else t('engine.link.file')
        if target:
            return t('engine.link.with_target', kind=kind, target=target)
        return t('engine.link.no_target', kind=kind)
    return t('engine.link.cloud')


def unsafe_attributes(meta):
    # OneDrive folders carry a cloud reparse tag yet hold local files; see cleaners.unsafe.
    return cleaners.unsafe(meta)


def checked_stat(path, parents=False):
    if parents:
        for ancestor in reversed(Path(path).parents):
            meta = os.lstat(ancestor)
            if unsafe_attributes(meta) or not stat.S_ISDIR(meta.st_mode):
                raise OSError(t('engine.err.skip_parent', path=ancestor))
    meta = os.lstat(path)
    if unsafe_attributes(meta):
        raise OSError(t('engine.err.skip_item', path=path))
    return meta


def snapshot(meta):
    # Python 3.12's Windows path and handle stats can report different st_ctime values.
    return meta.st_size, meta.st_mtime_ns, getattr(meta, 'st_birthtime_ns', meta.st_ctime_ns)


def connect(database):
    connection = sqlite3.connect(database, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA trusted_schema=OFF')
    return connection


@dataclass(slots=True)
class Frame:
    path: str
    parent: str | None
    entries: object
    info: dict
    size: int = 0
    count: int = 0


class _StoragePropertyQuery(ct.Structure):
    _fields_ = [
        ('PropertyId', wt.DWORD),
        ('QueryType', wt.DWORD),
        ('AdditionalParameters', ct.c_byte * 1),
    ]


class _DeviceSeekPenaltyDescriptor(ct.Structure):
    _fields_ = [
        ('Version', wt.DWORD),
        ('Size', wt.DWORD),
        ('IncursSeekPenalty', wt.BOOLEAN),
    ]


class _DiskExtent(ct.Structure):
    _fields_ = [
        ('DiskNumber', wt.DWORD),
        ('StartingOffset', ct.c_longlong),
        ('ExtentLength', ct.c_longlong),
    ]


class _VolumeDiskExtents(ct.Structure):
    _fields_ = [
        ('NumberOfDiskExtents', wt.DWORD),
        ('Extents', _DiskExtent * 1),
    ]


def _query_seek_penalty(handle, device_io_control) -> bool | None:
    """Query StorageDeviceSeekPenaltyProperty on an open volume or disk handle."""
    query = _StoragePropertyQuery(7, 0)
    desc = _DeviceSeekPenaltyDescriptor()
    returned = wt.DWORD()
    ok = device_io_control(
        handle,
        0x002D1400,
        ct.byref(query),
        ct.sizeof(query),
        ct.byref(desc),
        ct.sizeof(desc),
        ct.byref(returned),
        None,
    )
    if ok and returned.value >= ct.sizeof(_DeviceSeekPenaltyDescriptor):
        return bool(desc.IncursSeekPenalty)
    return None


def detect_storage_kind(path: str) -> str:
    """Detect whether path resides on an SSD, HDD, removable, network, or optical drive."""
    drive = os.path.splitdrive(os.path.abspath(path))[0]
    if drive.startswith('\\\\'):
        return 'network'
    if os.name != 'nt' or not (len(drive) == 2 and drive[1] == ':' and drive[0].isalpha()):
        return 'unknown'

    try:
        kernel = ct.WinDLL('kernel32', use_last_error=True)
        get_drive_type = kernel.GetDriveTypeW
        get_drive_type.restype = wt.UINT
        get_drive_type.argtypes = [wt.LPCWSTR]

        drive_type = get_drive_type(drive + '\\')
        if drive_type == 4:
            return 'network'
        if drive_type == 5:
            return 'optical'
        if drive_type == 6:
            return 'ssd'
        if drive_type not in (2, 3):
            return 'unknown'

        create_file = kernel.CreateFileW
        create_file.restype = wt.HANDLE
        create_file.argtypes = [
            wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE,
        ]
        device_io_control = kernel.DeviceIoControl
        device_io_control.restype = wt.BOOL
        device_io_control.argtypes = [
            wt.HANDLE, wt.DWORD, ct.c_void_p, wt.DWORD,
            ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p,
        ]
        close_handle = kernel.CloseHandle
        close_handle.restype = wt.BOOL
        close_handle.argtypes = [wt.HANDLE]

        bad_handle = ct.c_void_p(-1).value
        seek_penalty = None
        handle = create_file(f'\\\\.\\{drive}', 0, 7, None, 3, 0, None)
        if handle not in (None, bad_handle):
            try:
                seek_penalty = _query_seek_penalty(handle, device_io_control)
                if seek_penalty is None:
                    extents = _VolumeDiskExtents()
                    returned = wt.DWORD()
                    if (
                        device_io_control(
                            handle,
                            0x00560000,
                            None,
                            0,
                            ct.byref(extents),
                            ct.sizeof(extents),
                            ct.byref(returned),
                            None,
                        )
                        and extents.NumberOfDiskExtents >= 1
                    ):
                        phys_path = f'\\\\.\\PhysicalDrive{extents.Extents[0].DiskNumber}'
                        phys_handle = create_file(phys_path, 0, 7, None, 3, 0, None)
                        if phys_handle not in (None, bad_handle):
                            try:
                                seek_penalty = _query_seek_penalty(phys_handle, device_io_control)
                            finally:
                                close_handle(phys_handle)
            finally:
                close_handle(handle)

        if seek_penalty is True:
            return 'hdd'
        if seek_penalty is False:
            return 'ssd' if drive_type == 3 else 'removable'
        return 'removable' if drive_type == 2 else 'unknown'
    except (OSError, AttributeError, ValueError):
        return 'unknown'


def scan_worker_count(path: str, storage_kind: str | None = None) -> int:
    """Return optimal directory-walk worker thread count for the target storage kind."""
    cpu = os.cpu_count() or 4
    kind = storage_kind or detect_storage_kind(path)
    counts = {
        'ssd': min(12, max(4, cpu)),
        'hdd': 2,
        'optical': 1,
        'network': 4,
        'removable': min(6, max(4, cpu)),
    }
    return counts.get(kind, min(8, max(4, cpu)))


def _walk_parallel(root, policy, exclusions, excluded_names, cancel, win_managed_msg, on_batch):
    """Traverse a directory tree in parallel using os.scandir and stream batches to on_batch."""
    work = deque([(root, None)])
    active = 0
    cond = threading.Condition()
    results_queue = queue.Queue(maxsize=256)
    n_workers = scan_worker_count(root)

    def worker():
        nonlocal active
        while not cancel.is_set():
            with cond:
                while not work and active > 0 and not cancel.is_set():
                    cond.wait(timeout=0.05)
                if cancel.is_set() or not work:
                    break
                dir_path, parent_path = work.pop()
                active += 1
            dir_size = 0
            dir_count = 0
            file_batch = []
            issues_batch = []
            subdirs = []
            try:
                info = policy.folder(dir_path)
                with os.scandir(dir_path) as it:
                    for entry in it:
                        if cancel.is_set():
                            break
                        lower_name = entry.name.lower()
                        if lower_name in {'$recycle.bin', 'system volume information'}:
                            issues_batch.append((entry.path, win_managed_msg))
                            continue
                        if lower_name in excluded_names and normal(entry.path) in exclusions:
                            continue
                        try:
                            meta = entry.stat(follow_symlinks=False)
                            if unsafe_attributes(meta) or entry.is_symlink():
                                issues_batch.append((entry.path, link_reason(entry.path, meta)))
                            elif stat.S_ISDIR(meta.st_mode):
                                subdirs.append((entry.path, dir_path))
                            elif stat.S_ISREG(meta.st_mode):
                                ext = os.path.splitext(lower_name)[1]
                                kind, advice, reason, what = policy.classify(
                                    entry.path, meta, dir_path, entry.name, ext, lower=lower_name, info=info
                                )
                                sz = meta.st_size
                                file_batch.append((
                                    entry.name, ext, kind, what, advice, reason,
                                    sz, meta.st_mtime_ns, getattr(meta, 'st_birthtime_ns', meta.st_ctime_ns),
                                ))
                                dir_size += sz
                                dir_count += 1
                        except OSError as error:
                            issues_batch.append((entry.path, error))
            except OSError as error:
                issues_batch.append((dir_path, error))
            with cond:
                if subdirs and not cancel.is_set():
                    work.extend(subdirs)
                active -= 1
                cond.notify_all()
            item = (dir_path, parent_path, dir_size, dir_count, file_batch, issues_batch)
            results_queue.put(item)

    def run_workers():
        threads = [threading.Thread(target=worker, daemon=True) for _ in range(n_workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        results_queue.put(None)

    threading.Thread(target=run_workers, daemon=True).start()
    while True:
        item = results_queue.get()
        if item is None:
            break
        on_batch(*item)


def scan(connection, roots, cancel, progress, exclusions=(), *, fast=False, stage=None, trace=None, conflict_trace=None, phase=None, cache_dir=None):
    connection.execute('PRAGMA journal_mode=WAL')
    connection.execute('PRAGMA synchronous=FULL')
    connection.execute('PRAGMA temp_store=MEMORY')
    connection.execute('PRAGMA cache_size=-65536')
    return _scan_core(
        connection, roots, cancel, progress, exclusions,
        fast=fast, stage=stage, trace=trace, conflict_trace=conflict_trace, phase=phase, cache_dir=cache_dir,
    )


def _scan_core(connection, roots, cancel, progress, exclusions=(), *, fast=False, stage=None, trace=None, conflict_trace=None, phase=None, cache_dir=None):
    connection.executescript(TABLES_SCHEMA)
    connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
    policy = Policy()
    exclusions = {normal(path) for path in exclusions}
    excluded_names = {os.path.basename(path) for path in exclusions}
    win_managed_msg = t('engine.skip.windows_managed')
    files = []
    issues = []
    folder_parent = {}
    totals = {}
    string_ids = {}
    folder_ids = {}
    postorder = True
    count = total = skipped = 0
    next_update = 0

    write_seconds = 0.0
    write_batches = 0

    def sid(text):
        idx = string_ids.get(text)
        if idx is None:
            idx = len(string_ids)
            string_ids[text] = idx
        return idx

    def fid(folder_path):
        idx = folder_ids.get(folder_path)
        if idx is None:
            idx = len(folder_ids)
            folder_ids[folder_path] = idx
        return idx

    def issue(path, reason):
        nonlocal skipped
        skipped += 1
        if skipped <= 200:
            issues.append((path, str(reason)))

    def flush_files():
        nonlocal write_seconds, write_batches
        if files:
            if trace:
                started = time.perf_counter()
            connection.executemany(
                'INSERT INTO files_raw(folder_id, name, ext, kind, what_id, advice, reason_id, size, mtime, ctime) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                files,
            )
            if trace:
                write_seconds += time.perf_counter() - started
                write_batches += 1
            files.clear()

    def on_batch(dir_path, parent_path, dir_size, dir_count, file_batch, issues_batch):
        nonlocal count, total, next_update
        folder_id = fid(dir_path)
        folder_parent[dir_path] = parent_path
        totals[dir_path] = [dir_size, dir_count]
        if file_batch:
            files.extend(
                (folder_id, name, ext, kind, sid(what), advice, sid(reason), sz, mt, ct)
                for name, ext, kind, what, advice, reason, sz, mt, ct in file_batch
            )
            count += dir_count
            total += dir_size
        if issues_batch:
            for ipath, ireason in issues_batch:
                issue(ipath, ireason)
        if len(files) >= 16384:
            flush_files()
        now = time.monotonic()
        if now >= next_update:
            progress(count, total, skipped, dir_path)
            next_update = now + 0.2

    def finish_root():
        nonlocal write_seconds, write_batches
        flush_files()
        trace('root_done', root=root, files=count - count_before, skipped=skipped - skipped_before,
              seconds=time.perf_counter() - root_started, walk_classify_write_seconds=time.perf_counter() - walk_started,
              file_insert_seconds=write_seconds, file_insert_batches=write_batches)
        write_seconds = 0.0
        write_batches = 0

    # Eliminate overlapping roots before walking them.
    normalized = sorted({normal(path): os.path.abspath(path) for path in roots}.items(),
                        key=lambda pair: len(pair[0]))
    selected = {}
    for location, path in normalized:
        if not any(within(location, previous) for previous in selected):
            selected[location] = path

    for root in selected.values():
        if cancel.is_set():
            break
        if trace:
            root_started = time.perf_counter()
            count_before, skipped_before = count, skipped
            trace('root_start', root=root)
        try:
            if not stat.S_ISDIR(checked_stat(root, parents=True).st_mode) or normal(root) in exclusions:
                raise OSError(t('engine.err.need_dir'))
        except OSError as error:
            issue(root, error)
            if trace:
                trace('root_skipped', root=root, reason=str(error))
            continue
        scandir = os.scandir
        drive, suffix = os.path.splitdrive(root)
        method = t('engine.method.standard')
        if fast and len(drive) == 2 and drive[1] == ':' and suffix == os.sep:
            last_stage = 0

            def mft_progress(done, estimated):
                nonlocal last_stage
                now = time.monotonic()
                if stage and now - last_stage >= 0.35:
                    stage(root, t('engine.method.mft_progress', done=done, estimated=estimated), False)
                    last_stage = now
                if phase and done == estimated:
                    phase('merge')

            if stage:
                stage(root, t('engine.method.mft_opening'), False)
            try:
                index = ntfs.open_index(root, cancel, mft_progress, trace=trace, conflict_trace=conflict_trace, cache_dir=cache_dir)
                if index is None or cancel.is_set():
                    break
                scandir = index.scandir
                method = t('engine.method.mft_fast')
            except ntfs.UnsupportedMft as error:
                method = t('engine.method.standard_reason', reason=error)
            except OSError as error:
                code = getattr(error, 'winerror', None)
                reason = t('engine.method.mft_admin') if code in (5, 1314) else t('engine.method.mft_read_err', err=code or error)
                method = t('engine.method.standard_reason', reason=reason)
        elif fast:
            method = t('engine.method.mft_ntfs_only')
        if trace:
            walk_started = time.perf_counter()
            trace('method', root=root, method='directory' if scandir is os.scandir else 'mft', detail=method)
        if stage:
            stage(root, method, True)

        if scandir is os.scandir:
            postorder = False
            _walk_parallel(root, policy, exclusions, excluded_names, cancel, win_managed_msg, on_batch)
            if trace:
                finish_root()
            continue

        try:
            stack = [Frame(root, None, scandir(root), policy.folder(root))]
        except OSError as error:
            issue(root, error)
            continue
        try:
            while stack and not cancel.is_set():
                frame = stack[-1]
                now = time.monotonic()
                if now >= next_update:
                    progress(count, total, skipped, frame.path)
                    next_update = now + 0.2
                try:
                    entry = next(frame.entries, None)
                except OSError as error:
                    issue(frame.path, error)
                    entry = None
                if entry is None:
                    frame.entries.close()
                    stack.pop()
                    folder_parent[frame.path] = frame.parent
                    totals[frame.path] = [frame.size, frame.count]
                    continue
                lower_name = entry.name.lower()
                if lower_name in {'$recycle.bin', 'system volume information'}:
                    issue(entry.path, win_managed_msg)
                    continue
                if lower_name in excluded_names and normal(entry.path) in exclusions:
                    continue
                try:
                    meta = entry.stat(follow_symlinks=False)
                    if unsafe_attributes(meta) or entry.is_symlink():
                        issue(entry.path, link_reason(entry.path, meta))
                    elif stat.S_ISDIR(meta.st_mode):
                        stack.append(Frame(entry.path, frame.path, scandir(entry.path), policy.folder(entry.path)))
                    elif stat.S_ISREG(meta.st_mode):
                        ext = os.path.splitext(lower_name)[1]
                        kind, advice, reason, what = policy.classify(
                            entry.path, meta, frame.path, entry.name, ext, lower=lower_name, info=frame.info
                        )
                        files.append((fid(frame.path), entry.name, ext, kind, sid(what), advice,
                                      sid(reason), *snapshot(meta)))
                        count += 1
                        total += meta.st_size
                        frame.count += 1
                        frame.size += meta.st_size
                except OSError as error:
                    issue(entry.path, error)
                if len(files) >= 16384:
                    flush_files()
        finally:
            while stack:
                frame = stack.pop()
                frame.entries.close()
                folder_parent[frame.path] = frame.parent
                totals[frame.path] = [frame.size, frame.count]
        if trace:
            finish_root()

    if trace:
        started = time.perf_counter()
    if phase:
        phase('folders')
    flush_files()
    if issues:
        connection.executemany('INSERT INTO issues(path, reason) VALUES (?, ?)', issues)
    # MFT traversal closes children before parents, including cancellation unwinding.
    # Parallel directory workers may deliver folders in either order.
    paths = folder_parent if postorder else sorted(folder_parent, key=len, reverse=True)
    for path in paths:
        parent = folder_parent[path]
        if parent is not None and parent in totals:
            sz, cnt = totals[path]
            totals[parent][0] += sz
            totals[parent][1] += cnt
    if totals:
        for path in totals:
            fid(path)
        connection.executemany(
            'INSERT INTO folders_raw(id, path, parent_id, size, count) VALUES (?,?,?,?,?)',
            ((folder_ids[path], path, folder_ids.get(folder_parent[path]), sz, cnt) for path, (sz, cnt) in totals.items()),
        )
    if string_ids:
        connection.executemany(
            'INSERT INTO strings(id, val) VALUES (?,?)',
            ((idx, text) for text, idx in string_ids.items()),
        )
    if trace:
        trace('folder_totals', seconds=time.perf_counter() - started, folders=len(totals))
        started = time.perf_counter()
    if phase:
        phase('indexes')
    for statement in INDEXES_SCHEMA.strip().rstrip(';').split(';'):
        connection.execute(statement)
    if trace:
        trace('sqlite_indexes', seconds=time.perf_counter() - started)
        started = time.perf_counter()
    if phase:
        phase('commit')
    connection.commit()
    if trace:
        trace('commit', seconds=time.perf_counter() - started)
    return count, total, skipped


_REAL_SCAN = scan


def scan_to_file(
    destination,
    roots,
    cancel,
    progress,
    exclusions=(),
    *,
    fast=False,
    stage=None,
    trace=None,
    conflict_trace=None,
    phase=None,
    cache_dir=None,
    previous_db=None,
    preview_db=None,
    on_preview=None,
    force_python=False,
):
    """Scan roots directly into a SQLite destination file using the native Rust engine when available."""
    dest_path = Path(destination)
    if not force_python and scan is _REAL_SCAN and native_scanner.find_binary() is not None:
        config = native_scanner.build_config(
            roots,
            dest_path,
            exclusions,
            fast=fast,
            preview_db=preview_db,
            previous_db=previous_db,
            trace=trace is not None,
            conflict_trace=conflict_trace is not None or trace is not None,
            schema_version=SCHEMA_VERSION,
        )
        return native_scanner.run_native_scan(
            config,
            cancel,
            progress,
            stage=stage,
            phase=phase,
            trace=trace,
            conflict_trace=conflict_trace,
            on_preview=on_preview,
        )

    methods = {}

    def stage_wrapper(root, message, selected):
        if selected and root:
            methods[root] = message
        if stage:
            stage(root, message, selected)

    connection = sqlite3.connect(str(dest_path))
    connection.row_factory = sqlite3.Row
    try:
        connection.execute('PRAGMA trusted_schema=OFF')
        if scan is _REAL_SCAN:
            connection.execute('PRAGMA journal_mode=OFF')
            connection.execute('PRAGMA synchronous=OFF')
            connection.execute('PRAGMA temp_store=MEMORY')
            connection.execute('PRAGMA cache_size=-131072')
            connection.execute('PRAGMA locking_mode=EXCLUSIVE')
            count, total, skipped = _scan_core(
                connection,
                roots,
                cancel,
                progress,
                exclusions,
                fast=fast,
                stage=stage_wrapper,
                trace=trace,
                conflict_trace=conflict_trace,
                phase=phase,
                cache_dir=cache_dir,
            )
            connection.execute('PRAGMA locking_mode=NORMAL')
            connection.execute('PRAGMA journal_mode=DELETE')
        else:
            count, total, skipped = scan(
                connection,
                roots,
                cancel,
                progress,
                exclusions,
                fast=fast,
                stage=stage_wrapper,
                trace=trace,
                conflict_trace=conflict_trace,
                phase=phase,
                cache_dir=cache_dir,
            )
    finally:
        connection.close()
    try:
        with dest_path.open('r+b') as stream:
            os.fsync(stream.fileno())
    except OSError:
        pass
    return count, total, skipped, {'methods': methods, 'incremental': False, 'cancelled': cancel.is_set()}


class Cancelled(Exception):
    pass


def checked_file(row):
    meta = checked_stat(row['path'], parents=True)
    if not stat.S_ISREG(meta.st_mode) or snapshot(meta) != (row['size'], row['mtime'], row['ctime']):
        raise OSError(t('engine.err.changed_since_scan'))
    return meta


def _new_hasher(full):
    if _blake3 is not None:
        return _blake3(max_threads=_blake3.AUTO) if full else _blake3()
    return hashlib.sha256()


def fingerprint_algorithm():
    return 'blake3' if _blake3 is not None else 'sha256'


def fingerprint(row, cancel, full):
    if cancel.is_set():
        raise Cancelled
    meta = checked_file(row)
    identity = (meta.st_dev, meta.st_ino)
    digest = _new_hasher(full)
    with open(row['path'], 'rb') as stream:
        current = os.fstat(stream.fileno())
        if (current.st_dev, current.st_ino) != identity or snapshot(current) != snapshot(meta):
            raise OSError(t('engine.err.changed_on_open'))
        if full:
            while data := stream.read(BLOCK):
                if cancel.is_set():
                    raise Cancelled
                digest.update(data)
        else:
            for offset in sorted({0, max(0, (meta.st_size - SAMPLE) // 2), max(0, meta.st_size - SAMPLE)}):
                stream.seek(offset)
                digest.update(stream.read(SAMPLE))
        current = os.fstat(stream.fileno())
        if snapshot(current) != snapshot(meta):
            raise OSError(t('engine.err.changed_during_compare'))
    current = checked_file(row)
    if (current.st_dev, current.st_ino) != identity:
        raise OSError(t('engine.err.replaced_during_compare'))
    return digest.hexdigest(), identity if meta.st_ino else ('path', row['path']), meta.st_nlink


def _iter_candidate_chunks(candidates, chunk_limit=64):
    """Yield (first_path, [(size, [row, ...]), ...]) batches of size groups up to chunk_limit rows."""
    batch = []
    batch_rows = 0
    first_path = None
    for size, rows in groupby(candidates, key=lambda row: row['size']):
        group = list(rows)
        if not group:
            continue
        if first_path is None:
            first_path = group[0]['path']
        batch.append((size, group))
        batch_rows += len(group)
        if batch_rows >= chunk_limit:
            yield first_path, batch
            batch = []
            batch_rows = 0
            first_path = None
    if batch:
        yield first_path, batch


def compare(connection, minimum, cancel, progress):
    skipped = []
    checked = groups = reclaim = 0
    next_update = 0
    if is_normalized(connection):
        candidates = connection.execute('''
            SELECT f.* FROM files f WHERE f.size IN (
                SELECT size FROM files_raw WHERE size >= ? GROUP BY size HAVING count(*) > 1
            ) ORDER BY f.size DESC, f.id
        ''', (max(1, minimum),))
    else:
        candidates = connection.execute('''
            SELECT * FROM files WHERE size IN (
                SELECT size FROM files WHERE size >= ? GROUP BY size HAVING count(*) > 1
            ) ORDER BY size DESC, id
        ''', (max(1, minimum),))

    def update(path):
        nonlocal next_update
        if cancel.is_set():
            raise Cancelled
        now = time.monotonic()
        if now >= next_update:
            progress(checked, groups, reclaim, path)
            next_update = now + 0.25

    def sample_one(row):
        if cancel.is_set():
            raise Cancelled
        return fingerprint(row, cancel, False)

    connection.execute('DELETE FROM duplicates')
    pool = None
    try:
        for first_path, batch in _iter_candidate_chunks(candidates):
            if cancel.is_set():
                raise Cancelled
            if pool is None:
                sample_workers = min(4, max(2, scan_worker_count(first_path)))
                pool = ThreadPoolExecutor(max_workers=sample_workers)
            futures = [
                (size, row, pool.submit(sample_one, row))
                for size, group in batch
                for row in group
            ]
            sampled_by_size = defaultdict(lambda: defaultdict(list))
            seen_by_size = defaultdict(set)
            for size, row, future in futures:
                update(row['path'])
                try:
                    digest, identity, links = future.result()
                    if identity not in seen_by_size[size]:
                        sampled_by_size[size][digest].append((row, identity, links))
                        seen_by_size[size].add(identity)
                    checked += 1
                except OSError as error:
                    skipped.append((row['path'], str(error)))
            for size, _ in batch:
                sampled = sampled_by_size.get(size)
                if not sampled:
                    continue
                for bucket in sampled.values():
                    if len(bucket) < 2:
                        continue
                    verified = defaultdict(list)
                    for row, expected, _ in bucket:
                        update(row['path'])
                        try:
                            digest, identity, links = fingerprint(row, cancel, True)
                            if identity != expected:
                                raise OSError(t('engine.err.replaced_after_sample'))
                            verified[digest].append((row['id'], links))
                        except OSError as error:
                            skipped.append((row['path'], str(error)))
                    for digest, matches in verified.items():
                        if len(matches) < 2:
                            continue
                        linked = sum(links != 1 for _, links in matches)
                        estimate = (len(matches) - max(1, linked)) * size
                        connection.executemany(
                            'INSERT INTO duplicates VALUES (?,?,?,?)',
                            ((file_id, digest, estimate, links) for file_id, links in matches),
                        )
                        groups += 1
                        reclaim += estimate
        if cancel.is_set():
            raise Cancelled
        connection.execute('DELETE FROM plan')
    except BaseException:
        connection.rollback()
        raise
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    connection.commit()
    return checked, groups, reclaim, len(skipped), skipped[:200]


def scan_roots(connection):
    if is_normalized(connection):
        return sorted(normal(row['path']) for row in connection.execute('SELECT path FROM folders_raw WHERE parent_id IS NULL'))
    return sorted(normal(row['path']) for row in connection.execute('SELECT path FROM folders WHERE parent IS NULL'))


BASELINE_KEEP = 5


def scope_hash(roots):
    key = '\n'.join(sorted(normal(path) for path in roots))
    return hashlib.sha256(key.encode('utf-8')).hexdigest()[:12]


def baselines_dir(directory):
    return Path(directory) / 'baselines'


def list_baselines(directory, roots, exclude_date=None):
    """Return [(captured_ns, Path), ...] newest-first for matching scan roots."""
    if not roots:
        return []
    folder = baselines_dir(directory)
    if not folder.is_dir():
        return []
    prefix = f'auto-{scope_hash(roots)}-'
    found = []
    for path in folder.glob(f'{prefix}*.diskscan'):
        connection = None
        try:
            connection = connect(path.resolve().as_uri() + '?mode=ro')
            meta = connection.execute('SELECT version, captured FROM baseline_meta LIMIT 1').fetchone()
            if not meta or meta['version'] != 1:
                continue
            captured = meta['captured']
            if exclude_date is not None and captured == exclude_date:
                continue
            found.append((captured, path))
        except (OSError, sqlite3.Error):
            continue
        finally:
            if connection is not None:
                connection.close()
    found.sort(key=lambda item: item[0], reverse=True)
    return found


def prune_baselines(directory, roots, keep=BASELINE_KEEP):
    folder = baselines_dir(directory)
    if not folder.is_dir():
        return
    for temp in folder.glob('*.tmp'):
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
    entries = list_baselines(directory, roots)
    for _, old_path in entries[keep:]:
        try:
            old_path.unlink(missing_ok=True)
        except OSError:
            pass


TREND_DEPTH = 4  # scan root plus three folder levels, e.g. C:\Users\name\Downloads
TREND_MINIMUM = 1024 ** 2  # smaller folders cannot matter in a "grew the most" list


def trends_dir(directory):
    return Path(directory) / 'trends'


def save_trend_summary(connection, directory, scan_date):
    """Store the total and per-folder sizes of one scan in a small file for the dashboard.

    The folders table already holds each folder's total, so only the top levels are read,
    never the file list. A folder above the deepest level counts only what its listed
    subfolders do not, so no byte appears twice.
    """
    roots = scan_roots(connection)
    if not roots:
        return None
    folder = trends_dir(directory)
    scope = scope_hash(roots)
    target = folder / f'{scope}-{scan_date}.json'
    if target.is_file():
        return target
    if is_normalized(connection):
        rows = connection.execute('''
            WITH RECURSIVE top(id, path, parent, size, depth) AS (
                SELECT id, path, NULL, size, 1 FROM folders_raw WHERE parent_id IS NULL
                UNION ALL
                SELECT f.id, f.path, top.path, f.size, top.depth + 1 FROM folders_raw f JOIN top ON f.parent_id = top.id
                WHERE top.depth < ?)
            SELECT path, parent, size, depth FROM top''', (TREND_DEPTH,)).fetchall()
    else:
        rows = connection.execute('''
            WITH RECURSIVE top(path, parent, size, depth) AS (
                SELECT path, parent, size, 1 FROM folders WHERE parent IS NULL
                UNION ALL
                SELECT f.path, f.parent, f.size, top.depth + 1 FROM folders f JOIN top ON f.parent = top.path
                WHERE top.depth < ?)
            SELECT path, parent, size, depth FROM top''', (TREND_DEPTH,)).fetchall()
    own = {row[0]: row[2] for row in rows}
    total = 0
    for path, parent, size, depth in rows:
        if depth == 1:
            total += size
        elif parent in own:
            own[parent] -= size
    record = {'version': 1, 'captured': scan_date, 'total': total,
              'folders': {path: size for path, size in own.items() if size >= TREND_MINIMUM}}
    folder.mkdir(parents=True, exist_ok=True)
    temp = target.with_suffix('.tmp')
    try:
        temp.write_text(json.dumps(record, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    saved = sorted(folder.glob(f'{scope}-*.json'), key=lambda path: int(path.stem.rsplit('-', 1)[1]), reverse=True)
    for old in saved[BASELINE_KEEP:]:
        try:
            old.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def auto_save_baseline(db_path, directory, scan_date, cancel=None):
    """Persist a compact baseline snapshot for a completed scan, keeping the latest N per scope."""
    if not db_path or not Path(db_path).is_file() or not scan_date:
        return None
    connection = connect(Path(db_path).resolve().as_uri() + '?mode=ro')
    try:
        roots = scan_roots(connection)
        if not roots:
            return None
        try:
            save_trend_summary(connection, directory, scan_date)
        except (OSError, sqlite3.Error):
            pass  # the trend is optional; the baseline below must still be saved
        folder = baselines_dir(directory)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / f'auto-{scope_hash(roots)}-{scan_date}.diskscan'
        if target.is_file():
            return target
        temp = folder / f'auto-{scope_hash(roots)}-{scan_date}.tmp'
        try:
            save_baseline(connection, temp, cancel, scan_date)
            if cancel is not None and cancel.is_set():
                raise Cancelled
            os.replace(temp, target)
        finally:
            temp.unlink(missing_ok=True)
        prune_baselines(directory, roots)
        return target
    finally:
        connection.close()


def save_baseline(connection, destination, cancel, scan_date):
    baseline = connect(destination)
    try:
        baseline.executescript('''
            CREATE TABLE baseline_meta (version INTEGER, captured INTEGER);
            CREATE TABLE baseline_roots (path TEXT PRIMARY KEY);
            CREATE TABLE baseline_files (path TEXT PRIMARY KEY COLLATE NOCASE, size INTEGER NOT NULL);
        ''')
        baseline.execute('INSERT INTO baseline_meta VALUES (1, ?)', (scan_date,))
        baseline.executemany('INSERT INTO baseline_roots VALUES (?)', ((path,) for path in scan_roots(connection)))
        source = connection.execute('SELECT path, size FROM files')
        while batch := source.fetchmany(4096):
            if cancel is not None and cancel.is_set():
                raise Cancelled
            baseline.executemany('INSERT INTO baseline_files VALUES (?,?)', batch)
        baseline.commit()
    finally:
        baseline.close()


def compare_baseline(connection, path, cancel):
    connection.execute('ATTACH DATABASE ? AS previous', (Path(path).resolve().as_uri() + '?mode=ro',))
    connection.set_progress_handler(cancel.is_set, 10_000)
    try:
        meta = connection.execute('SELECT version, captured FROM previous.baseline_meta LIMIT 1').fetchone()
        if not meta or meta['version'] != 1:
            raise ValueError(t('engine.err.baseline_version'))
        roots = [row['path'] for row in connection.execute('SELECT path FROM previous.baseline_roots ORDER BY path')]
        if roots != scan_roots(connection):
            raise ValueError(t('engine.err.baseline_roots'))
        with connection:
            connection.execute('DELETE FROM growth')
            connection.execute('''
                INSERT INTO growth
                SELECT f.id, coalesce(b.size, 0), f.size - coalesce(b.size, 0),
                       CASE WHEN b.path IS NULL THEN 'new' WHEN f.size > b.size THEN 'grown' ELSE 'shrunk' END
                FROM files f LEFT JOIN previous.baseline_files b ON b.path=f.path
                WHERE b.path IS NULL OR b.size != f.size
            ''')
            count, grown, smaller = connection.execute('''
                SELECT count(*), coalesce(sum(max(delta, 0)), 0), coalesce(sum(min(delta, 0)), 0) FROM growth
            ''').fetchone()
        return meta['captured'], count, grown, smaller
    except sqlite3.Error as error:
        if cancel.is_set():
            raise Cancelled from error
        raise ValueError(t('engine.err.baseline_read', error=error)) from error
    finally:
        connection.set_progress_handler(None, 0)
        connection.execute('DETACH DATABASE previous')


PLAN_MINIMUM = 1024 ** 2  # files under 1 MB barely move the total and made plans take minutes


def cleanup_plan(connection, volume, target, cancel, allocation, progress=None):
    """Pick deletable files, then verified duplicate copies, on one volume until target bytes are reached."""
    policy = Policy()
    prefix = normal(volume).rstrip(os.sep) + os.sep
    # Stored paths keep the drive letter's real case; a range on the indexed path column avoids a full scan.
    low, high = prefix.upper(), prefix.upper()[:-1] + chr(ord(os.sep) + 1)
    connection.set_progress_handler(cancel.is_set, 20000)
    try:
        green_vals = verdict.db_values(verdict.GREEN)
        amber_vals = verdict.db_values(verdict.AMBER)
        if is_normalized(connection):
            deletable = connection.execute('''
                SELECT r.id,
                       CASE WHEN substr(d.path, -1) IN ('\\', '/') THEN d.path || r.name ELSE d.path || '\\' || r.name END AS path,
                       d.path AS folder, r.name, r.ext, r.kind, sw.val AS what, r.advice, sr.val AS reason,
                       r.size, r.mtime, r.ctime, NULL AS keep, 'deletable' AS action
                FROM files_raw r
                JOIN folders_raw d ON d.id = r.folder_id
                LEFT JOIN strings sw ON sw.id = r.what_id
                LEFT JOIN strings sr ON sr.id = r.reason_id
                WHERE r.advice IN (?, ?) AND r.size >= ? AND d.path >= ? AND d.path < ?
                ORDER BY r.size DESC, r.id''', (*green_vals, PLAN_MINIMUM, low, high)).fetchall()
        else:
            deletable = connection.execute('''
                SELECT f.*, NULL AS keep, 'deletable' AS action FROM files f
                WHERE f.advice IN (?, ?) AND f.path >= ? AND f.path < ? AND f.size >= ?
                ORDER BY f.size DESC, f.id''', (*green_vals, low, high, PLAN_MINIMUM)).fetchall()
        # One kept copy per duplicate group: prefer a copy on another volume, then a protected one, then the oldest.
        copies = connection.execute('''
            WITH grouped AS MATERIALIZED (
                SELECT f.*, d.digest, d.links,
                       first_value(f.path) OVER (
                           PARTITION BY d.digest
                           ORDER BY CASE WHEN NOT (f.path >= ? AND f.path < ?) THEN 0
                                         WHEN d.links <> 1 OR f.advice NOT IN (?, ?, ?, ?) THEN 1 ELSE 2 END,
                                    f.mtime, f.path) AS keep
                FROM duplicates d JOIN files f ON f.id=d.id)
            SELECT *, 'duplicate' AS action FROM grouped
            WHERE advice IN (?, ?) AND path <> keep AND path >= ? AND path < ?
            ORDER BY size DESC, id''', (low, high, *green_vals, *amber_vals, *amber_vals, low, high)).fetchall()
    except sqlite3.OperationalError as error:
        if cancel.is_set():
            raise Cancelled from error
        raise
    finally:
        connection.set_progress_handler(None, 0)
    rows = []
    total = skipped = 0
    candidates = deletable + copies
    for index, row in enumerate(candidates):
        if cancel.is_set():
            raise Cancelled
        if progress and index % 200 == 0:
            progress(index, len(candidates), total, row['path'])
        try:
            meta = checked_file(row)
            if meta.st_nlink != 1 or policy.classify(row['path'], meta)[1] != verdict.normalize(row['advice']):
                raise OSError(t('engine.err.plan_eligibility'))
            estimate = allocation(row['path'])
        except OSError:
            skipped += 1
            continue
        if estimate <= 0:
            continue
        rows.append((len(rows) + 1, row['id'], estimate, row['action'], row['keep']))
        total += estimate
        if total >= target:
            break
    if cancel.is_set():
        raise Cancelled
    with connection:
        connection.execute('DELETE FROM plan')
        connection.executemany('INSERT INTO plan VALUES (?,?,?,?,?)', rows)
    return volume, target, total, len(rows), skipped


class _FileMeta:
    __slots__ = ('st_size', 'st_mtime')

    def __init__(self, st_size, st_mtime):
        self.st_size = st_size
        self.st_mtime = st_mtime


def upgrade_game_classification(db_path, cancel=None):
    """Backfill games and repair shader classifications on older scan indexes."""
    connection = sqlite3.connect(db_path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA trusted_schema=OFF')
    if cancel is not None:
        connection.set_progress_handler(cancel, 10_000)
    try:
        current_ver = connection.execute('PRAGMA user_version').fetchone()[0]
        if current_ver >= SCHEMA_VERSION:
            return 0
        if current_ver >= 5:
            with connection:
                connection.execute('BEGIN IMMEDIATE')
                if ((cancel is not None and cancel())
                        or connection.execute('PRAGMA user_version').fetchone()[0] != current_ver):
                    return 0
                connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
            return 0
        policy = Policy()
        cols = 'id, path, folder, name, ext, kind, what, advice, reason, size, mtime'
        updates_by_id = {}

        if current_ver < 3:
            hints = verdict.GAME_PATH_HINTS
            matched_folders = []
            for row in connection.execute('SELECT path FROM folders'):
                if cancel is not None and cancel():
                    return 0
                path = row['path']
                lower = path.lower()
                if not any(hint in lower for hint in hints):
                    continue
                info = policy.folder(path)
                if 'game' in info and 'cache' not in info and 'hf' not in info and not info.get('ollama'):
                    matched_folders.append((normal(path), path))
            matched_folders.sort(key=lambda pair: len(pair[0]))
            kept_norms = []
            minimal_roots = []
            for norm_path, orig_path in matched_folders:
                if not any(within(norm_path, prev) for prev in kept_norms):
                    kept_norms.append(norm_path)
                    minimal_roots.append(orig_path)

            candidates = {}
            for root in minimal_roots:
                if cancel is not None and cancel():
                    return 0
                prefix = root.rstrip(os.sep) + os.sep
                upper = prefix[:-1] + chr(ord(os.sep) + 1)
                for row in connection.execute(f'SELECT {cols} FROM files WHERE path >= ? AND path < ?', (prefix, upper)):
                    candidates[row['id']] = row
            if verdict.GAME_EXT:
                placeholders = ','.join('?' for _ in verdict.GAME_EXT)
                for row in connection.execute(
                    f'SELECT {cols} FROM files WHERE ext IN ({placeholders})', tuple(verdict.GAME_EXT)
                ):
                    candidates[row['id']] = row

            for row in candidates.values():
                if cancel is not None and cancel():
                    return 0
                meta = _FileMeta(row['size'], (row['mtime'] or 0) / 1e9)
                kind, advice, reason, what = policy.classify(row['path'], meta, row['folder'], row['name'], row['ext'])
                if kind == 'game' and (kind, advice, reason, what) != (row['kind'], row['advice'], row['reason'], row['what']):
                    updates_by_id[row['id']] = (kind, advice, reason, what, row['id'])

        shader_updated = False
        roots = {normal(path) for path in cleaners.configured_paths(cleaners.BY_KEY['shader_cache'])}
        if not roots:
            return 0  # Retry when the profile configuration is available.
        prefixes = tuple(root.rstrip(os.sep) + os.sep for root in roots)

        def in_shader_cache(path):
            location = normal(path)
            return location in roots or location.startswith(prefixes)

        connection.create_function('in_shader_cache', 1, in_shader_cache, deterministic=True)
        for row in connection.execute(f'SELECT {cols} FROM files WHERE in_shader_cache(path)'):
            if cancel is not None and cancel():
                return 0
            meta = _FileMeta(row['size'], (row['mtime'] or 0) / 1e9)
            kind, advice, reason, what = policy.classify(row['path'], meta, row['folder'], row['name'], row['ext'])
            if (kind, advice, reason, what) != (row['kind'], row['advice'], row['reason'], row['what']):
                updates_by_id[row['id']] = (kind, advice, reason, what, row['id'])
                shader_updated = True

        all_updates = list(updates_by_id.values())
        with connection:
            connection.execute('BEGIN IMMEDIATE')
            if ((cancel is not None and cancel())
                    or connection.execute('PRAGMA user_version').fetchone()[0] != current_ver):
                return 0
            if all_updates:
                connection.executemany('UPDATE files SET kind=?, advice=?, reason=?, what=? WHERE id=?', all_updates)
            if shader_updated:
                connection.execute('DELETE FROM plan')
            if cancel is not None and cancel():
                raise Cancelled
            connection.execute(f'PRAGMA user_version = {SCHEMA_VERSION}')
        return len(all_updates)
    except Cancelled:
        return 0
    except sqlite3.OperationalError:
        if cancel is not None and cancel():
            return 0
        raise
    finally:
        connection.set_progress_handler(None, 0)
        connection.close()
