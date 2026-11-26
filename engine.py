"""Local filesystem inventory and content comparison."""

import hashlib
import os
import sqlite3
import stat
import time
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

import cleaners
import ntfs
import verdict

GIB = 1024 ** 3
DAY = 86400
REPARSE = 0x400
OFFLINE_OR_RECALL = 0x1000 | 0x40000 | 0x400000
SAMPLE = 256 * 1024
BLOCK = 4 * 1024 * 1024
SCHEMA = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE, folder TEXT, name TEXT, ext TEXT,
    kind TEXT, what TEXT, advice TEXT, reason TEXT, size INTEGER, mtime INTEGER, ctime INTEGER
);
CREATE TABLE folders (path TEXT PRIMARY KEY, parent TEXT, size INTEGER, count INTEGER);
CREATE TABLE issues (id INTEGER PRIMARY KEY, path TEXT, reason TEXT);
CREATE TABLE duplicates (id INTEGER PRIMARY KEY, digest TEXT, reclaim INTEGER, links INTEGER);
CREATE TABLE growth (id INTEGER PRIMARY KEY, previous INTEGER, delta INTEGER, change TEXT);
CREATE TABLE plan (rank INTEGER PRIMARY KEY, id INTEGER UNIQUE, estimate INTEGER, action TEXT, keep TEXT);
CREATE INDEX files_size ON files(size DESC);
CREATE INDEX files_advice ON files(advice);
CREATE INDEX folders_parent ON folders(parent, size DESC);
CREATE INDEX duplicates_digest ON duplicates(digest);
"""

RECYCLABLE = (verdict.GREEN, verdict.AMBER)
normal = verdict.normal


def within(path, root):
    return verdict.within(path, root)


class Policy(verdict.Judge):
    """Scan-time classifier: what a file is and whether it can be deleted."""

    def classify(self, path, meta, folder=None, name=None, ext=None):
        kind, what, advice, reason = self.judge(path, meta, folder, name, ext)
        return kind, advice, reason, what


def link_reason(path, meta):
    """Explain why a link or cloud placeholder is skipped, naming the link target."""
    attrs = getattr(meta, 'st_file_attributes', 0)
    if attrs & REPARSE:
        try:
            target = os.readlink(path).removeprefix('\\\\?\\')
        except (OSError, ValueError):
            target = None
        kind = '資料夾連結' if stat.S_ISDIR(meta.st_mode) else '符號連結'
        if target:
            return f'{kind} → {target}。實際檔案在目標位置，掃到那裡時已計入，這裡略過以免重複計算。'
        return f'{kind}或掛載點。實際資料在別處，這裡略過以免重複計算。'
    return '雲端預留項目：只存在雲端、沒有下載到這台電腦，不佔本機空間。'


def unsafe_attributes(meta):
    # OneDrive folders carry a cloud reparse tag yet hold local files; see cleaners.unsafe.
    return cleaners.unsafe(meta)


def checked_stat(path, parents=False):
    if parents:
        for ancestor in reversed(Path(path).parents):
            meta = os.lstat(ancestor)
            if unsafe_attributes(meta) or not stat.S_ISDIR(meta.st_mode):
                raise OSError(f'略過連結或離線路徑：{ancestor}')
    meta = os.lstat(path)
    if unsafe_attributes(meta):
        raise OSError(f'略過連結或離線項目：{path}')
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
    size: int = 0
    count: int = 0


def scan(connection, roots, cancel, progress, exclusions=(), *, live=False, fast=False, stage=None):
    if live:
        connection.execute('PRAGMA journal_mode=WAL')
        connection.execute('PRAGMA synchronous=NORMAL')
    connection.executescript(SCHEMA)
    policy = Policy()
    exclusions = {normal(path) for path in exclusions}
    excluded_names = {os.path.basename(path) for path in exclusions}
    files = []
    folders = []
    count = total = skipped = 0
    next_update = 0

    def issue(path, reason):
        nonlocal skipped
        skipped += 1
        if skipped <= 200:
            connection.execute('INSERT INTO issues(path, reason) VALUES (?, ?)', (path, str(reason)))

    upsert_folder = '''INSERT INTO folders VALUES (?,?,?,?) ON CONFLICT(path) DO UPDATE
                       SET size=excluded.size, count=excluded.count'''

    def flush():
        connection.executemany('INSERT INTO files(path, folder, name, ext, kind, advice, reason, what, size, mtime, ctime) '
                               'VALUES (?,?,?,?,?,?,?,?,?,?,?)', files)
        connection.executemany(upsert_folder, folders)
        files.clear()
        folders.clear()

    def publish(stack):
        if live:
            flush()
            size = entries = 0
            active = []
            for frame in reversed(stack):
                size += frame.size
                entries += frame.count
                active.append((frame.path, frame.parent, size, entries))
            connection.executemany(upsert_folder, active)
            connection.commit()
        progress(count, total, skipped, stack[-1].path)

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
        try:
            if not stat.S_ISDIR(checked_stat(root, parents=True).st_mode) or normal(root) in exclusions:
                raise OSError('掃描範圍須為可存取的資料夾')
        except OSError as error:
            issue(root, error)
            continue
        scandir = os.scandir
        drive, suffix = os.path.splitdrive(root)
        method = '一般掃描'
        if fast and len(drive) == 2 and drive[1] == ':' and suffix == os.sep:
            last_stage = 0

            def mft_progress(done, estimated):
                nonlocal last_stage
                now = time.monotonic()
                if stage and now - last_stage >= 0.35:
                    stage(root, f'讀取 NTFS MFT 索引 · {done:,} / {estimated:,} 筆記錄', False)
                    last_stage = now

            if stage:
                stage(root, '正在開啟 NTFS MFT', False)
            try:
                index = ntfs.open_index(root, cancel, mft_progress)
                if index is None or cancel.is_set():
                    break
                scandir = index.scandir
                method = 'NTFS MFT 快速掃描'
            except ntfs.UnsupportedMft as error:
                method = f'一般掃描（{error}）'
            except OSError as error:
                code = getattr(error, 'winerror', None)
                reason = '開啟 MFT 需要系統管理員權限' if code in (5, 1314) else f'Windows 無法讀取 MFT（{code or error}）'
                method = f'一般掃描（{reason}）'
        elif fast:
            method = '一般掃描（MFT 僅適用於整個 NTFS 磁碟）'
        if stage:
            stage(root, method, True)
        try:
            stack = [Frame(root, None, scandir(root))]
        except OSError as error:
            issue(root, error)
            continue
        try:
            while stack and not cancel.is_set():
                frame = stack[-1]
                now = time.monotonic()
                if now >= next_update:
                    publish(stack)
                    next_update = now + (0.5 if live else 0.25)
                try:
                    entry = next(frame.entries, None)
                except OSError as error:
                    issue(frame.path, error)
                    entry = None
                if entry is None:
                    frame.entries.close()
                    stack.pop()
                    folders.append((frame.path, frame.parent, frame.size, frame.count))
                    if stack:
                        stack[-1].size += frame.size
                        stack[-1].count += frame.count
                    if len(folders) >= 2048:
                        flush()
                    continue
                lower_name = entry.name.lower()
                if lower_name in {'$recycle.bin', 'system volume information'}:
                    issue(entry.path, '改由 Windows 管理')
                    continue
                if lower_name in excluded_names and normal(entry.path) in exclusions:
                    continue
                try:
                    meta = entry.stat(follow_symlinks=False)
                    if unsafe_attributes(meta) or entry.is_symlink():
                        issue(entry.path, link_reason(entry.path, meta))
                    elif stat.S_ISDIR(meta.st_mode):
                        stack.append(Frame(entry.path, frame.path, scandir(entry.path)))
                    elif stat.S_ISREG(meta.st_mode):
                        ext = os.path.splitext(lower_name)[1]
                        kind, advice, reason, what = policy.classify(entry.path, meta, frame.path, entry.name, ext)
                        files.append((entry.path, frame.path, entry.name, ext, kind, advice,
                                      reason, what, *snapshot(meta)))
                        count += 1
                        total += meta.st_size
                        frame.count += 1
                        frame.size += meta.st_size
                except OSError as error:
                    issue(entry.path, error)
                if len(files) >= 4096:
                    flush()
        finally:
            while stack:
                frame = stack.pop()
                frame.entries.close()
                folders.append((frame.path, frame.parent, frame.size, frame.count))
                if stack:
                    stack[-1].size += frame.size
                    stack[-1].count += frame.count

    flush()
    connection.commit()
    return count, total, skipped


class Cancelled(Exception):
    pass


def checked_file(row):
    meta = checked_stat(row['path'], parents=True)
    if not stat.S_ISREG(meta.st_mode) or snapshot(meta) != (row['size'], row['mtime'], row['ctime']):
        raise OSError('檔案自掃描後已變更，請重新掃描')
    return meta


def fingerprint(row, cancel, full):
    meta = checked_file(row)
    identity = (meta.st_dev, meta.st_ino)
    digest = hashlib.sha256()
    with open(row['path'], 'rb') as stream:
        current = os.fstat(stream.fileno())
        if (current.st_dev, current.st_ino) != identity or snapshot(current) != snapshot(meta):
            raise OSError('開啟時檔案已變更')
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
            raise OSError('比對期間檔案已變更')
    current = checked_file(row)
    if (current.st_dev, current.st_ino) != identity:
        raise OSError('比對期間檔案已替換')
    return digest.hexdigest(), identity if meta.st_ino else ('path', row['path']), meta.st_nlink


def compare(connection, minimum, cancel, progress):
    skipped = []
    checked = groups = reclaim = 0
    next_update = 0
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

    connection.execute('DELETE FROM duplicates')
    try:
        for size, rows in groupby(candidates, key=lambda row: row['size']):
            sampled = defaultdict(list)
            seen = set()
            for row in rows:
                update(row['path'])
                try:
                    digest, identity, links = fingerprint(row, cancel, False)
                    if identity not in seen:
                        sampled[digest].append((row, identity, links))
                        seen.add(identity)
                    checked += 1
                except OSError as error:
                    skipped.append((row['path'], str(error)))
            for bucket in sampled.values():
                if len(bucket) < 2:
                    continue
                verified = defaultdict(list)
                for row, expected, _ in bucket:
                    update(row['path'])
                    try:
                        digest, identity, links = fingerprint(row, cancel, True)
                        if identity != expected:
                            raise OSError('取樣後檔案已替換')
                        verified[digest].append((row['id'], links))
                    except OSError as error:
                        skipped.append((row['path'], str(error)))
                for digest, matches in verified.items():
                    if len(matches) < 2:
                        continue
                    linked = sum(links != 1 for _, links in matches)
                    estimate = (len(matches) - max(1, linked)) * size
                    connection.executemany('INSERT INTO duplicates VALUES (?,?,?,?)',
                                           ((file_id, digest, estimate, links) for file_id, links in matches))
                    groups += 1
                    reclaim += estimate
        if cancel.is_set():
            raise Cancelled
        connection.execute('DELETE FROM plan')
    except BaseException:
        connection.rollback()
        raise
    connection.commit()
    return checked, groups, reclaim, len(skipped), skipped[:200]


def scan_roots(connection):
    return sorted(normal(row['path']) for row in connection.execute('SELECT path FROM folders WHERE parent IS NULL'))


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
            if cancel.is_set():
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
            raise ValueError('基準檔版本不相容')
        roots = [row['path'] for row in connection.execute('SELECT path FROM previous.baseline_roots ORDER BY path')]
        if roots != scan_roots(connection):
            raise ValueError('基準與本次掃描的磁碟或資料夾範圍不同，請用相同範圍重掃')
        with connection:
            connection.execute('DELETE FROM growth')
            connection.execute('''
                INSERT INTO growth
                SELECT f.id, coalesce(b.size, 0), f.size - coalesce(b.size, 0),
                       CASE WHEN b.path IS NULL THEN '新出現' WHEN f.size > b.size THEN '變大' ELSE '變小' END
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
        raise ValueError(f'無法讀取磁碟巡覽基準檔。{error}') from error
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
        deletable = connection.execute('''
            SELECT f.*, NULL AS keep, '可刪除' AS action FROM files f
            WHERE f.advice=? AND f.path >= ? AND f.path < ? AND f.size >= ?
            ORDER BY f.size DESC, f.id''', (verdict.GREEN, low, high, PLAN_MINIMUM)).fetchall()
        # One kept copy per duplicate group: prefer a copy on another volume, then a protected one, then the oldest.
        copies = connection.execute('''
            WITH grouped AS MATERIALIZED (
                SELECT f.*, d.digest, d.links,
                       first_value(f.path) OVER (
                           PARTITION BY d.digest
                           ORDER BY CASE WHEN NOT (f.path >= ? AND f.path < ?) THEN 0
                                         WHEN d.links <> 1 OR f.advice NOT IN (?, ?) THEN 1 ELSE 2 END,
                                    f.mtime, f.path) AS keep
                FROM duplicates d JOIN files f ON f.id=d.id)
            SELECT *, '重複副本' AS action FROM grouped
            WHERE advice=? AND path <> keep AND path >= ? AND path < ?
            ORDER BY size DESC, id''', (low, high, verdict.GREEN, verdict.AMBER, verdict.AMBER, low, high)).fetchall()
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
            if meta.st_nlink != 1 or policy.classify(row['path'], meta)[1] != row['advice']:
                raise OSError('清理資格已變更')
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
