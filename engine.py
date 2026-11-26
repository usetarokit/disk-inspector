"""Local filesystem inventory and content comparison."""

import hashlib
import os
import re
import sqlite3
import stat
import time
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from importlib.util import source_from_cache
from functools import lru_cache
from pathlib import Path

import ntfs

GIB = 1024 ** 3
DAY = 86400
REPARSE = 0x400
OFFLINE_OR_RECALL = 0x1000 | 0x40000 | 0x400000
PROTECTED_ATTRS = 0x1 | 0x2 | 0x4
SAMPLE = 256 * 1024
BLOCK = 4 * 1024 * 1024
PROTECTED_NAMES = {
    '$recycle.bin', 'system volume information', 'windows', 'windows.old',
    'program files', 'program files (x86)', 'programdata', 'recovery',
    'windowsapps', '.git', 'node_modules', '.venv', 'wp system', 'wpsystem',
}
PYTHON_BUILD_DIR = re.compile(r'temp\..+[-.]cpython-\d+(?:[._-].*)?$', re.IGNORECASE)
PYTHON_BUILD_EXTENSIONS = {'.o', '.obj', '.exp', '.ilk', '.pdb', '.lib', '.a', '.d', '.res', '.pch', '.tlog'}

SCHEMA = """
CREATE TABLE files (
    id INTEGER PRIMARY KEY, path TEXT UNIQUE, folder TEXT, name TEXT, ext TEXT,
    kind TEXT, advice TEXT, reason TEXT, size INTEGER, mtime INTEGER, ctime INTEGER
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

FILE_TYPES = {
    '影片': 'mp4 mkv mov avi wmv m4v webm mts m2ts ts mpg mpeg flv',
    '照片與設計': 'jpg jpeg png gif webp heic heif tiff raw dng cr2 nef arw psd psb ai svg',
    '音訊': 'mp3 wav flac aac m4a ogg opus aiff',
    '壓縮檔': 'zip rar 7z tar gz bz2 xz zst tgz',
    '安裝程式與映像': 'iso img msi msix appx exe cab',
    '虛擬機與容器': 'vhd vhdx vmdk vdi qcow qcow2 ova ovf avhdx',
    '備份與郵件': 'bak backup tib wim esd pst ost bkf',
    '資料庫與資料集': 'db sqlite sqlite3 mdb accdb ldf mdf sql parquet h5 feather csv',
    '文件': 'pdf doc docx ppt pptx xls xlsx txt md rtf odt epub',
    '程式與專案': 'py js tsx c cpp cs rs go json ipynb sln blend prproj aep drp',
    '模型與資源': 'gguf safetensors pt onnx ckpt pth pak bundle asset unitypackage',
    '日誌與傾印': 'log dmp etl',
}
EXTENSIONS = {f'.{ext}': kind for kind, extensions in FILE_TYPES.items()
              for ext in extensions.split()}
SENSITIVE_KINDS = {
    '虛擬機與容器': '可能是虛擬機的磁碟或快照。請從虛擬機或容器工具確認用途。',
    '備份與郵件': '可能是備份、系統映像或郵件資料。確認保留政策及復原需求。',
    '資料庫與資料集': '可能是應用程式或專案正在使用的資料。先確認來源和備份。',
    '程式與專案': '可能是專案檔或來源素材。先確認依賴和備份。',
    '模型與資源': '可能是模型或遊戲資源。先確認應用程式的依賴。',
}


def normal(path):
    return os.path.normcase(os.path.abspath(path))


def within(path, root):
    prefix = root.rstrip(os.sep) + os.sep
    return path == root or path.startswith(prefix)


class Policy:
    def __init__(self):
        home = Path.home()
        local = Path(os.environ.get('LOCALAPPDATA') or home / 'AppData' / 'Local')
        self.temp = normal(local / 'Temp')
        self.local = normal(local)
        self.personal = [normal(home / name) for name in (
            'Downloads', 'Documents', 'Desktop', 'Videos', 'Pictures', 'Music')]
        self.protected = [normal(os.environ[key]) for key in (
            'WINDIR', 'ProgramFiles', 'ProgramFiles(x86)', 'ProgramData', 'APPDATA')
            if os.environ.get(key)]
        self.cloud = [normal(value) for key, value in os.environ.items()
                      if key.lower().startswith('onedrive') and value and os.path.isabs(value)]
        self.now = time.time()
        self.folder_rules = lru_cache(maxsize=512)(self._folder_rules)
        windows = Path(os.environ.get('WINDIR', r'C:\Windows'))
        program_data = Path(os.environ.get('ProgramData', r'C:\ProgramData'))
        self.system_areas = {
            normal(windows / 'Temp'): ('Windows 暫存', '系統及安裝程式的暫存。請到 Windows 儲存空間的暫存檔頁面檢查。'),
            normal(windows / 'SoftwareDistribution' / 'Download'): ('Windows Update', 'Windows Update 的下載區，可能仍有待安裝更新。請用 Windows 儲存空間或磁碟清理。'),
            normal(windows / 'SoftwareDistribution' / 'DeliveryOptimization' / 'Cache'): ('傳遞最佳化', 'Windows 更新與應用程式共用的下載快取。請用磁碟清理的「傳遞最佳化檔案」。'),
            normal(windows / 'ServiceProfiles' / 'NetworkService' / 'AppData' / 'Local' / 'Microsoft' / 'Windows' / 'DeliveryOptimization' / 'Cache'): ('傳遞最佳化', 'Windows 更新與應用程式共用的下載快取。請用磁碟清理的「傳遞最佳化檔案」。'),
            normal(windows / 'Installer'): ('安裝維護快取', 'Windows Installer 維護快取，修復、更新或解除安裝時可能需要。'),
            normal(program_data / 'Package Cache'): ('安裝維護快取', '安裝程式的維護快取，修復或解除安裝時可能需要。'),
            normal(program_data / 'Microsoft' / 'ClickToRun'): ('Office 更新', 'Office Click-to-Run 的更新和維護資料。請從 Office 帳戶頁面或組織管理工具確認。'),
        }
        for key in ('ProgramFiles', 'ProgramFiles(x86)', 'ProgramW6432'):
            if root := os.environ.get(key):
                office = Path(root) / 'Microsoft Office' / 'Updates'
                self.system_areas[normal(office / 'Download')] = (
                    'Office 更新', 'Office Click-to-Run 的 Download 下載區。請先在 Office 的「檔案 → 帳戶」確認更新狀態。')
                self.system_areas[normal(office / 'Apply')] = (
                    'Office 更新', 'Office Click-to-Run 的 Apply 待套用區。可能仍在等待安裝，請先查看 Office 更新狀態。')

    @staticmethod
    def cloud_name(name):
        return name.startswith(('onedrive', 'dropbox', 'icloud')) or name == 'google drive'

    def _folder_rules(self, folder):
        location = normal(folder)
        parts = Path(location).parts[1:]
        system = next((rule for root, rule in self.system_areas.items() if within(location, root)), None)
        cloud = any(map(self.cloud_name, parts)) or any(within(location, root) for root in self.cloud)
        protected = any(part in PROTECTED_NAMES for part in parts) or any(within(location, root) for root in self.protected)
        local = within(location, self.local)
        cache = False
        if local:
            relative = Path(os.path.relpath(location, self.local)).parts
            browser = relative[:3] in {('google', 'chrome', 'user data'),
                                      ('microsoft', 'edge', 'user data'),
                                      ('bravesoftware', 'brave-browser', 'user data')}
            chromium = browser and len(relative) >= 5 and relative[4] in {'cache', 'code cache', 'gpucache'}
            firefox = relative[:3] == ('mozilla', 'firefox', 'profiles') and len(relative) >= 5 and relative[4] == 'cache2'
            cache = chromium or firefox or relative[:1] in {('d3dscache',), ('crashdumps',)} or within(location, self.temp)
        personal = any(within(location, root) for root in self.personal)
        return parts, system, cloud, protected, local, cache, personal, self.generated(parts)

    def classify(self, path, meta, folder=None, name=None, ext=None):
        path = os.fspath(path)
        name = name or os.path.basename(path)
        ext = os.path.splitext(name)[1].lower() if ext is None else ext
        parts, system, cloud, protected, local, cache, personal, generated = self.folder_rules(folder or os.path.dirname(path))
        kind = EXTENSIONS.get(ext, '其他檔案')
        attrs = getattr(meta, 'st_file_attributes', 0)
        if system:
            return system[0], '唯讀', system[1]
        python_artifact = self.python_artifact(path, parts, ext)
        if python_artifact:
            generated = python_artifact[:2]
        evidence = '\n' + python_artifact[1] if python_artifact else ''
        if generated:
            kind, generated_reason = generated
        name = name.lower()
        if cloud or self.cloud_name(name):
            return kind, '唯讀', '同步資料。請用雲端程式的釋出空間功能，以免同步刪除。' + evidence
        if attrs & PROTECTED_ATTRS or protected or name in PROTECTED_NAMES:
            return kind, '唯讀', '系統、隱藏、唯讀或應用程式管理的檔案。請用 Windows 設定或原程式管理。' + evidence
        if local:
            if cache:
                if self.now - meta.st_mtime < 7 * DAY:
                    return '暫存與快取', '近期暫存', '最近 7 天有修改，可能仍在使用。'
                return '暫存與快取', '清理候選', '已知暫存、可重建快取或當機傾印。請先關閉相關程式。'
            return kind, '唯讀', '應用程式資料。請從原程式清除或解除安裝。' + evidence
        if ('appdata' in parts or name == 'appdata') and not personal:
            return kind, '唯讀', '應用程式資料。請從原程式管理。' + evidence
        if generated:
            return kind, python_artifact[2] if python_artifact else '需確認用途', generated_reason
        if kind in SENSITIVE_KINDS:
            return kind, '需確認用途', SENSITIVE_KINDS[kind]
        if personal:
            if 'downloads' in parts and kind == '安裝程式與映像':
                return kind, '逐一確認', '下載的安裝程式或映像。若已安裝，請確認是否還需要離線重裝或保留舊版本。'
            return kind, '逐一確認', '個人檔案。確認內容、備份及是否仍有專案引用後再整理。'
        return kind, '需確認用途', '請檢查來源、用途和備份。可在檔案總管開啟位置。'

    @staticmethod
    def python_artifact(path, directories, ext):
        if ext in {'.pyc', '.pyo'}:
            kind = 'Python 位元組碼'
            if ext == '.pyc' and directories[-1:] == ('__pycache__',):
                try:
                    source = source_from_cache(path)
                    meta = checked_stat(source)
                    if stat.S_ISREG(meta.st_mode):
                        return kind, f'找到對應原始碼：{source}。Python 可重新產生這份快取。', '可重建'
                except (ValueError, OSError):
                    pass
                return kind, '位元組碼快取，這次無法確認對應的 .py 原始碼，請先保留。', '需確認用途'
            return kind, '獨立的 Python 位元組碼，可能是只發佈 .pyc 的模組或舊版快取，請先確認用途。', '需確認用途'
        if ext in PYTHON_BUILD_EXTENSIONS and any(
            first == 'build' and PYTHON_BUILD_DIR.fullmatch(second)
            for first, second in zip(directories, directories[1:])
        ):
            return ('Python 編譯中間檔', '位於 Python 擴充模組的 build/temp.* 建置目錄。'
                    '物件檔和偵錯資料通常可重新建置，請先確認原始碼和工具鏈。', '需確認用途')
        return None

    @staticmethod
    def generated(directories):
        pairs = set(zip(directories, directories[1:]))
        if (set(directories) & {'.pytest_cache', '.mypy_cache', '.ruff_cache', '.turbo', '.vite'} or
                pairs & {('.next', 'cache'), ('node_modules', '.cache'), ('huggingface', 'hub')}):
            return '開發快取', '可重建的工具快取。清除後可能重新編譯、重新下載模型或失去離線使用能力。'
        for index, folder in enumerate(directories[:-1]):
            if folder == 'comfyui' and directories[index + 1] == 'temp':
                return 'ComfyUI 暫存', 'ComfyUI 的預覽或中間產物。先關閉 ComfyUI、確認是否仍需保留。'
            if folder == 'comfyui' and directories[index + 1] == 'output':
                return 'ComfyUI 輸出', 'ComfyUI 輸出可能是作品或包含工作流。請看內容再決定是否歸檔。'
        if set(directories) & {'.ipynb_checkpoints', 'wandb', 'lightning_logs'}:
            return '開發與訓練產物', '可能含筆記本備份、訓練日誌或檢查點。請確認實驗能否重現及是否仍有用途。'
        return None


def unsafe_attributes(meta):
    return getattr(meta, 'st_file_attributes', 0) & (REPARSE | OFFLINE_OR_RECALL)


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
        connection.executemany('INSERT INTO files VALUES (NULL,?,?,?,?,?,?,?,?,?,?)', files)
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
                        issue(entry.path, '連結、掛載點或雲端預留項目')
                    elif stat.S_ISDIR(meta.st_mode):
                        stack.append(Frame(entry.path, frame.path, scandir(entry.path)))
                    elif stat.S_ISREG(meta.st_mode):
                        ext = os.path.splitext(lower_name)[1]
                        kind, advice, reason = policy.classify(entry.path, meta, frame.path, entry.name, ext)
                        files.append((entry.path, frame.path, entry.name, ext, kind, advice,
                                      reason, *snapshot(meta)))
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


def cleanup_plan(connection, volume, target, cancel, allocation):
    policy = Policy()
    volume_prefix = normal(volume).rstrip(os.sep) + os.sep
    candidates = connection.execute('''
        WITH ranked AS (
            SELECT f.id, f.path, d.digest,
                first_value(f.path) OVER (
                    PARTITION BY d.digest
                    ORDER BY CASE WHEN substr(f.path, 1, ?) COLLATE NOCASE <> ? THEN 0
                                  WHEN d.links <> 1 OR f.advice NOT IN ('清理候選', '逐一確認') THEN 1 ELSE 2 END,
                             f.mtime, f.path
                ) AS keep
            FROM files f JOIN duplicates d ON f.id=d.id
        )
        SELECT f.*, r.keep, CASE WHEN f.advice='清理候選' THEN '快取' ELSE '重複副本' END AS action
        FROM files f LEFT JOIN ranked r ON f.id=r.id
        WHERE (f.advice='清理候選' OR (f.advice='逐一確認' AND r.keep <> f.path))
          AND NOT (r.keep IS NOT NULL AND r.keep=f.path)
          AND substr(f.path, 1, ?) COLLATE NOCASE = ?
        ORDER BY CASE WHEN f.advice='清理候選' THEN 0 ELSE 1 END, f.size DESC, f.id
    ''', (len(volume_prefix), volume_prefix, len(volume_prefix), volume_prefix))
    rows = []
    total = skipped = 0
    for row in candidates:
        if cancel.is_set():
            raise Cancelled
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
