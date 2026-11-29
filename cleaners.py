"""Known Windows, browser, developer-tool and AI caches.

Each target can be measured on its own, without a full disk scan. Automatic
cleanup removes files from a confirmed snapshot and preserves each cache root.
"""

import ctypes as ct
import glob
import os
import shutil
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import native_scanner
from i18n import t

SAFE, COST, INFO = 'safe', 'cost', 'info'
REPARSE = 0x400
OFFLINE = 0x1000 | 0x40000 | 0x400000
CLOUD_TAG, CLOUD_TAG_MASK = 0x9000001A, 0xFFFF0FFF  # IO_REPARSE_TAG_CLOUD and CLOUD_1..F
NO_WINDOW = 0x08000000
DAY = 86400


def safety_label(level):
    return t(f'cleaners.safety.{level}')


def group_label(group):
    return t(f'cleaners.group.{group}')


@dataclass(frozen=True)
class Target:
    key: str
    group: str
    paths: tuple
    safety: str
    command: tuple = ()
    command_only: bool = False
    min_age_days: float = 0
    admin: bool = False
    processes: tuple = ()

    @property
    def name(self):
        return t(f'cleaners.target.{self.key}.name')

    @property
    def note(self):
        return t(f'cleaners.target.{self.key}.note')

    @property
    def group_label(self):
        return group_label(self.group)

    def method(self):
        if self.key == 'recyclebin':
            return t('cleaners.method.recyclebin')
        if self.safety == INFO:
            return t('cleaners.method.manual')
        age = t('cleaners.method.age_suffix', days=self.min_age_days) if self.min_age_days else ''
        if self.command_only:
            return t('cleaners.method.manual')
        return t('cleaners.method.delete_contents', age=age)


@dataclass
class Measure:
    size: int = 0
    files: int = 0
    eligible: int = 0
    roots: list = field(default_factory=list)
    running: list = field(default_factory=list)
    tool: str | None = None


L, R, U, W, P = '%LOCALAPPDATA%', '%APPDATA%', '%USERPROFILE%', '%WINDIR%', '%ProgramData%'
CHROMIUM = ('Cache', 'Code Cache', 'GPUCache', 'DawnGraphiteCache', 'DawnWebGPUCache')
JETBRAINS = ('idea64.exe', 'pycharm64.exe', 'webstorm64.exe', 'rider64.exe', 'clion64.exe',
             'goland64.exe', 'phpstorm64.exe', 'rustrover64.exe', 'datagrip64.exe', 'studio64.exe')


def chromium(base):
    return tuple(rf'{L}\{base}\User Data\*\{name}' for name in CHROMIUM)


def electron_app(base):
    return tuple(rf'{R}\{base}\{name}' for name in
                 ('Cache', 'CachedData', 'CachedExtensionVSIXs', 'Code Cache', 'GPUCache', 'logs',
                  'DawnGraphiteCache', 'DawnWebGPUCache'))


GROUPS = ('windows', 'browsers', 'office', 'pkg', 'ide', 'ai', 'containers')

CATALOG = (
    # Windows
    Target('user_temp', 'windows', (r'%TEMP%',), SAFE, min_age_days=1),
    Target('windows_temp', 'windows', (rf'{W}\Temp',), SAFE, min_age_days=7, admin=True),
    Target('wu_download', 'windows', (rf'{W}\SoftwareDistribution\Download',), SAFE, min_age_days=10, admin=True),
    Target('delivery_opt', 'windows',
           (rf'{W}\ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache',),
           SAFE, command=('powershell', '-NoProfile', '-Command', 'Delete-DeliveryOptimizationCache -Force'),
           command_only=True, admin=True),
    Target('user_dumps', 'windows',
           (rf'{L}\CrashDumps', rf'{L}\Microsoft\Windows\WER\ReportArchive', rf'{L}\Microsoft\Windows\WER\ReportQueue'), SAFE),
    Target('system_dumps', 'windows',
           (rf'{W}\Minidump', rf'{W}\MEMORY.DMP', rf'{W}\LiveKernelReports',
            rf'{P}\Microsoft\Windows\WER\ReportArchive', rf'{P}\Microsoft\Windows\WER\ReportQueue'), SAFE, admin=True),
    Target('thumbcache', 'windows', (rf'{L}\Microsoft\Windows\Explorer\thumbcache_*.db',
                                     rf'{L}\Microsoft\Windows\Explorer\iconcache_*.db'), SAFE),
    Target('shader_cache', 'windows',
           (rf'{L}\D3DSCache', rf'{L}\NVIDIA\DXCache', rf'{L}\NVIDIA\GLCache', rf'{L}\AMD\DxCache',
            rf'{L}\AMD\DxcCache', rf'{L}\AMD\GLCache', rf'{L}\Intel\ShaderCache', rf'{L}Low\NVIDIA\PerDriverVersion\DXCache'), COST),
    Target('recyclebin', 'windows', (), COST),
    Target('windows_old', 'windows', (r'%SystemDrive%\Windows.old',), INFO),
    Target('hiberfil', 'windows', (r'%SystemDrive%\hiberfil.sys',), INFO),

    # Browsers
    Target('chrome', 'browsers', chromium(r'Google\Chrome'), SAFE, processes=('chrome.exe',)),
    Target('edge', 'browsers', chromium(r'Microsoft\Edge'), SAFE, processes=('msedge.exe',)),
    Target('brave', 'browsers', chromium(r'BraveSoftware\Brave-Browser'), SAFE, processes=('brave.exe',)),
    Target('firefox', 'browsers', (rf'{L}\Mozilla\Firefox\Profiles\*\cache2',), SAFE, processes=('firefox.exe',)),

    # Office and Teams
    Target('office_updates', 'office',
           (r'%ProgramFiles%\Microsoft Office\Updates\Download', r'%ProgramFiles(x86)%\Microsoft Office\Updates\Download'),
           SAFE, min_age_days=10, admin=True),
    Target('office_addins', 'office', (rf'{L}\Microsoft\Office\16.0\Wef',), SAFE,
           processes=('WINWORD.EXE', 'EXCEL.EXE', 'POWERPNT.EXE', 'OUTLOOK.EXE')),
    Target('outlook_attachments', 'office', (rf'{L}\Microsoft\Windows\INetCache\Content.Outlook',), SAFE,
           processes=('OUTLOOK.EXE',)),
    Target('office_filecache', 'office', (rf'{L}\Microsoft\Office\16.0\OfficeFileCache',), COST,
           processes=('WINWORD.EXE', 'EXCEL.EXE', 'POWERPNT.EXE', 'OUTLOOK.EXE', 'ONENOTE.EXE')),
    Target('teams', 'office',
           (rf'{L}\Packages\MSTeams_8wekyb3d8bbwe\LocalCache\Microsoft\MSTeams', rf'{R}\Microsoft\Teams\Cache',
            rf'{R}\Microsoft\Teams\Code Cache', rf'{R}\Microsoft\Teams\GPUCache', rf'{R}\Microsoft\Teams\Service Worker\CacheStorage'),
           COST, processes=('ms-teams.exe', 'Teams.exe')),
    Target('outlook_ost', 'office', (rf'{L}\Microsoft\Outlook\*.ost',), INFO),

    # Package managers
    Target('npm', 'pkg', (rf'{L}\npm-cache\_cacache', rf'{L}\npm-cache\_npx', rf'{L}\npm-cache\_logs'), SAFE,
           command=('npm', 'cache', 'clean', '--force')),
    Target('yarn', 'pkg', (rf'{L}\Yarn\Cache', rf'{L}\Yarn\Berry\cache'), SAFE, command=('yarn', 'cache', 'clean')),
    Target('pnpm', 'pkg', (rf'{L}\pnpm\store', rf'{L}\pnpm-store'), SAFE, command=('pnpm', 'store', 'prune'), command_only=True),
    Target('bun', 'pkg', (rf'{U}\.bun\install\cache',), SAFE, command=('bun', 'pm', 'cache', 'rm')),
    Target('pip', 'pkg', (rf'{L}\pip\Cache', rf'{L}\pip\cache'), SAFE, command=('pip', 'cache', 'purge')),
    Target('uv', 'pkg', (rf'{L}\uv\cache',), SAFE, command=('uv', 'cache', 'clean')),
    Target('poetry', 'pkg', (rf'{L}\pypoetry\Cache',), SAFE),
    Target('conda', 'pkg',
           (rf'{U}\anaconda3\pkgs', rf'{U}\miniconda3\pkgs', rf'{U}\miniforge3\pkgs', rf'{U}\mambaforge\pkgs',
            rf'{U}\.conda\pkgs', rf'{P}\anaconda3\pkgs', rf'{P}\miniconda3\pkgs'), SAFE,
           command=('conda', 'clean', '--all', '-y'), command_only=True),
    Target('nuget_http', 'pkg', (rf'{L}\NuGet\v3-cache', rf'{L}\NuGet\plugins-cache', rf'{L}\Temp\NuGetScratch'), SAFE,
           command=('dotnet', 'nuget', 'locals', 'http-cache', '--clear')),
    Target('nuget_packages', 'pkg', (rf'{U}\.nuget\packages',), COST,
           command=('dotnet', 'nuget', 'locals', 'global-packages', '--clear'), processes=('devenv.exe', 'rider64.exe')),
    Target('gradle', 'pkg', (rf'{U}\.gradle\caches', rf'{U}\.gradle\wrapper\dists'), COST,
           processes=('java.exe', 'studio64.exe', 'idea64.exe')),
    Target('maven', 'pkg', (rf'{U}\.m2\repository',), COST),
    Target('cargo', 'pkg', (rf'{U}\.cargo\registry\cache', rf'{U}\.cargo\registry\src', rf'{U}\.cargo\git\checkouts'), SAFE),
    Target('go_build', 'pkg', (rf'{L}\go-build',), SAFE, command=('go', 'clean', '-cache')),
    Target('go_mod', 'pkg', (rf'{U}\go\pkg\mod',), COST, command=('go', 'clean', '-modcache')),
    Target('pub', 'pkg', (rf'{L}\Pub\Cache',), COST, command=('dart', 'pub', 'cache', 'clean', '-f')),
    Target('composer', 'pkg', (rf'{L}\Composer',), SAFE, command=('composer', 'clear-cache')),
    Target('deno', 'pkg', (rf'{L}\deno',), SAFE),
    Target('vcpkg', 'pkg', (rf'{L}\vcpkg\archives', rf'{L}\vcpkg\downloads'), SAFE),
    Target('sccache', 'pkg', (rf'{L}\Mozilla\sccache\cache',), SAFE),
    Target('node_gyp', 'pkg', (rf'{L}\node-gyp\Cache', rf'{L}\electron\Cache', rf'{L}\electron-builder\Cache'), SAFE),
    Target('playwright', 'pkg', (rf'{L}\ms-playwright', rf'{U}\.cache\puppeteer', rf'{L}\Cypress\Cache'), COST),

    # IDEs
    Target('vscode', 'ide', electron_app('Code') + electron_app('Code - Insiders'), SAFE,
           processes=('Code.exe', 'Code - Insiders.exe')),
    Target('cursor', 'ide', electron_app('Cursor') + electron_app('Windsurf'), SAFE,
           processes=('Cursor.exe', 'Windsurf.exe')),
    Target('vscode_workspaces', 'ide',
           (rf'{R}\Code\User\workspaceStorage', rf'{R}\Cursor\User\workspaceStorage', rf'{R}\Windsurf\User\workspaceStorage'),
           COST, min_age_days=60, processes=('Code.exe', 'Cursor.exe', 'Windsurf.exe')),
    Target('vs_cache', 'ide',
           (rf'{L}\Microsoft\VisualStudio\*\ComponentModelCache', rf'{L}\Microsoft\VSApplicationInsights',
            rf'{L}\Microsoft\VisualStudio\*\Designer\ShadowCache'), SAFE, processes=('devenv.exe',)),
    Target('vs_packages', 'ide', (rf'{P}\Microsoft\VisualStudio\Packages',), COST, admin=True),
    Target('jetbrains', 'ide', (rf'{L}\JetBrains\*\caches', rf'{L}\JetBrains\*\log',
                                rf'{L}\Google\AndroidStudio*\caches'), SAFE, processes=JETBRAINS),
    Target('android_avd', 'ide', (rf'{U}\.android\avd', rf'{L}\Android\Sdk\system-images'), INFO),

    # AI
    Target('hf_hub', 'ai', (rf'{U}\.cache\huggingface\hub', r'%HF_HOME%\hub'), COST),
    Target('hf_xet', 'ai', (rf'{U}\.cache\huggingface\xet', r'%HF_HOME%\xet'), SAFE),
    Target('torch', 'ai', (rf'{U}\.cache\torch', r'%TORCH_HOME%'), COST),
    Target('ml_compile', 'ai', (rf'{U}\.triton\cache', rf'{R}\NVIDIA\ComputeCache',
                                rf'{L}\torch_extensions', r'%TEMP%\torchinductor_*'), SAFE),
    Target('ollama', 'ai', (rf'{U}\.ollama\models', r'%OLLAMA_MODELS%'), INFO),
    Target('lmstudio', 'ai', (rf'{U}\.lmstudio\models', rf'{U}\.cache\lm-studio\models'), INFO),

    # Containers
    Target('docker', 'containers',
           (rf'{L}\Docker\wsl\disk\docker_data.vhdx', rf'{L}\Docker\wsl\data\ext4.vhdx', rf'{L}\Docker\wsl\main\ext4.vhdx'), INFO),
    Target('wsl', 'containers', (rf'{L}\Packages\*\LocalState\ext4.vhdx', rf'{L}\wsl\*\ext4.vhdx'), INFO),
)
BY_KEY = {target.key: target for target in CATALOG}


def _system_tool(name):
    """Resolve Windows built-in CLI tools from System32 so PATH entries cannot hijack them."""
    sys_root = os.environ.get('SystemRoot') or os.environ.get('WINDIR') or r'C:\Windows'
    candidates = {
        'powershell': os.path.join(sys_root, 'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe'),
        'tasklist': os.path.join(sys_root, 'System32', 'tasklist.exe'),
    }
    fixed = candidates.get(name.lower())
    if fixed and os.path.isfile(fixed):
        return fixed
    return shutil.which(name)


def is_admin():
    try:
        return bool(ct.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin(script, args=()):
    shell32 = ct.WinDLL('shell32', use_last_error=True)
    shell32.ShellExecuteW.restype = ct.c_void_p
    shell32.ShellExecuteW.argtypes = (
        wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, wt.LPCWSTR, ct.c_int,
    )
    extra = [str(arg) for arg in args]
    if getattr(sys, 'frozen', False):
        params = subprocess.list2cmdline(extra)
        result = shell32.ShellExecuteW(None, 'runas', sys.executable, params, None, 1)
    else:
        executable = sys_executable()
        params = subprocess.list2cmdline([str(script), *extra])
        result = shell32.ShellExecuteW(None, 'runas', executable, params, None, 1)
    return int(result or 0) > 32


def sys_executable():
    executable = sys.executable
    windowed = os.path.join(os.path.dirname(executable), 'pythonw.exe')
    return windowed if os.path.isfile(windowed) else executable


def running_processes():
    try:
        tool = _system_tool('tasklist') or 'tasklist'
        output = subprocess.run([tool, '/FO', 'CSV', '/NH'], capture_output=True, text=True,
                                timeout=15, creationflags=NO_WINDOW, errors='replace').stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {line.split('","', 1)[0].strip('"').lower() for line in output.splitlines() if line.startswith('"')}


def normal(path):
    return os.path.normcase(os.path.abspath(path))


def within(path, root):
    path, root = normal(path), normal(root)
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def extended(path):
    path = os.path.abspath(path)
    return path if path.startswith('\\\\') else '\\\\?\\' + path


def plain_path(path):
    return path.removeprefix('\\\\?\\')


def cloud_folder(meta):
    """OneDrive and other sync roots carry a cloud reparse tag but are ordinary local folders."""
    attrs = getattr(meta, 'st_file_attributes', 0)
    tag = getattr(meta, 'st_reparse_tag', 0)
    return bool(attrs & REPARSE) and (tag & CLOUD_TAG_MASK) == CLOUD_TAG and not attrs & OFFLINE


def unsafe(meta):
    """Links, mount points and online-only placeholders: never followed, never counted."""
    if cloud_folder(meta):
        return 0
    return getattr(meta, 'st_file_attributes', 0) & (REPARSE | OFFLINE)


def configured_paths(target):
    """Expand catalog paths without consulting the filesystem."""
    for pattern in target.paths:
        expanded = os.path.expandvars(pattern)
        if '%' not in expanded and os.path.isabs(expanded):
            yield expanded


def resolve(target):
    """Existing files or folders for a target, without links and duplicates."""
    found = {}
    for expanded in configured_paths(target):
        for path in glob.glob(expanded) if any(char in expanded for char in '*?[') else [expanded]:
            try:
                meta = os.lstat(path)
            except OSError:
                meta = stat_from_parent(path)
            if meta is None or unsafe(meta):
                continue
            key = normal(path)
            if not any(within(key, other) for other in found):
                found = {other: value for other, value in found.items() if not within(other, key)}
                found[key] = (path, meta)
    return list(found.values())


def stat_from_parent(path):
    # Files such as hiberfil.sys refuse a direct stat but are listed by their folder.
    parent, name = os.path.split(path)
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                if entry.name.lower() == name.lower():
                    return entry.stat(follow_symlinks=False)
    except OSError:
        pass
    return None


def walk_files(root, cancel):
    """Yield (path, stat) for regular files below root, never following links."""
    stack = [extended(root)]
    while stack:
        if cancel.is_set():
            return
        folder = stack.pop()
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    try:
                        meta = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if unsafe(meta):
                        continue
                    if stat.S_ISDIR(meta.st_mode):
                        stack.append(entry.path)
                    elif stat.S_ISREG(meta.st_mode):
                        yield entry.path, meta
        except OSError:
            continue


def recycle_bin_size():
    class Info(ct.Structure):
        _fields_ = [('cbSize', wt.DWORD), ('i64Size', ct.c_longlong), ('i64NumItems', ct.c_longlong)]
    info = Info()
    info.cbSize = ct.sizeof(Info)
    if ct.windll.shell32.SHQueryRecycleBinW(None, ct.byref(info)) != 0:
        return 0, 0
    return info.i64Size, info.i64NumItems


def measure(target, cancel, running=frozenset(), excluded=()):
    result = Measure()
    result.running = [name for name in target.processes if name.lower() in running]
    if target.command:
        result.tool = _system_tool(target.command[0])
    if target.key == 'recyclebin':
        result.size, result.files = recycle_bin_size()
        result.eligible = result.size
        result.roots = ['shell:RecycleBinFolder'] if result.size else []
        return result
    cutoff = time.time() - target.min_age_days * DAY if target.min_age_days else float('inf')
    for path, meta in resolve(target):
        result.roots.append(path)
        if stat.S_ISREG(meta.st_mode):
            items = [(path, meta)]
        else:
            items = walk_files(path, cancel)
        for file_path, file_meta in items:
            if excluded and any(within(plain_path(file_path), root) for root in excluded):
                continue
            result.size += file_meta.st_size
            result.files += 1
            if file_meta.st_mtime <= cutoff:
                result.eligible += file_meta.st_size
    return result


def measure_batch(targets, cancel, running=frozenset(), excluded=(), on_target=None, *, force_python=False):
    """Measure all targets, delegating directory walks to parallel native Rust when available."""
    out = {}
    targets = list(targets)
    if force_python or native_scanner.find_binary() is None:
        for target in targets:
            if cancel.is_set():
                break
            res = measure(target, cancel, running, excluded)
            out[target.key] = res
            if on_target is not None:
                on_target(target, res)
        return out

    now = time.time()
    by_key = {tgt.key: tgt for tgt in targets}
    rust_tasks = []
    pending_bases = {}

    for target in targets:
        if cancel.is_set():
            break
        if target.key == 'recyclebin':
            res = measure(target, cancel, running, excluded)
            out[target.key] = res
            if on_target is not None:
                on_target(target, res)
            continue

        result = Measure()
        result.running = [name for name in target.processes if name.lower() in running]
        if target.command:
            result.tool = _system_tool(target.command[0])
        cutoff = now - target.min_age_days * DAY if target.min_age_days else float('inf')
        dir_roots = []
        for path, meta in resolve(target):
            result.roots.append(path)
            if stat.S_ISREG(meta.st_mode):
                if not (excluded and any(within(plain_path(path), root) for root in excluded)):
                    result.size += meta.st_size
                    result.files += 1
                    if meta.st_mtime <= cutoff:
                        result.eligible += meta.st_size
            else:
                dir_roots.append(path)

        if not dir_roots:
            out[target.key] = result
            if on_target is not None:
                on_target(target, result)
        else:
            pending_bases[target.key] = result
            rust_tasks.append({
                'id': target.key,
                'roots': dir_roots,
                'cutoff_ns': int(cutoff * 1_000_000_000) if target.min_age_days else None,
            })

    if rust_tasks and not cancel.is_set():
        def on_measured(tid, triple):
            target = by_key.get(tid)
            res = pending_bases.get(tid)
            if target is None or res is None:
                return
            d_size, d_files, d_eligible = triple
            res.size += d_size
            res.files += d_files
            res.eligible += d_eligible
            out[tid] = res
            if on_target is not None:
                on_target(target, res)

        native_res = native_scanner.run_measure_dirs(rust_tasks, excluded, cancel, on_measured=on_measured)
        if native_res is None:
            for target in targets:
                if target.key in out or cancel.is_set():
                    continue
                res = measure(target, cancel, running, excluded)
                out[target.key] = res
                if on_target is not None:
                    on_target(target, res)
        elif not cancel.is_set():
            for tid, res in pending_bases.items():
                if tid not in out:
                    out[tid] = res
                    if on_target is not None:
                        on_target(by_key[tid], res)

    return out


def can_clean(target, measured, admin):
    """Return None when the target may be cleaned, otherwise the reason it may not."""
    if target.safety == INFO:
        return t('cleaners.can_clean.info')
    if target.admin and not admin:
        return t('cleaners.can_clean.admin')
    if not measured or (not measured.eligible and target.key != 'recyclebin'):
        return t('cleaners.can_clean.empty')
    if target.key == 'recyclebin' and not measured.size:
        return t('cleaners.can_clean.recycle_empty')
    if target.command_only:
        return t('cleaners.can_clean.manual_scope', cmd=' '.join(target.command))
    return None


@dataclass(frozen=True, slots=True)
class CleanupEntry:
    name: str
    identity: tuple
    children: tuple | None  # None for files


@dataclass(slots=True)
class CleanupPlan:
    target: Target
    roots: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    size: int = 0
    files: int = 0
    recycle_bin: tuple | None = None


class FileIDInfo(ct.Structure):
    _fields_ = [('volume', ct.c_ulonglong), ('file_id', ct.c_ubyte * 16)]


def cleanup_identity(path, meta):
    if (not meta.st_ino or stat.S_ISLNK(meta.st_mode) or
            getattr(meta, 'st_file_attributes', 0) & (REPARSE | OFFLINE)):
        raise OSError(t('engine.err.skip_item', path=path))
    identity = (meta.st_dev, meta.st_ino, getattr(meta, 'st_birthtime_ns', meta.st_ctime_ns),
                stat.S_IFMT(meta.st_mode))
    if stat.S_ISREG(meta.st_mode):
        identity += (meta.st_size, meta.st_mtime_ns, meta.st_nlink)
    return identity


@cache
def cleanup_api():
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
    kernel.CreateFileW.restype = wt.HANDLE
    kernel.CloseHandle.argtypes = (wt.HANDLE,)
    kernel.CloseHandle.restype = wt.BOOL
    kernel.GetFileInformationByHandleEx.argtypes = (wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    kernel.GetFileInformationByHandleEx.restype = wt.BOOL
    kernel.SetFileInformationByHandle.argtypes = (wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
    kernel.SetFileInformationByHandle.restype = wt.BOOL
    return kernel


@contextmanager
def locked_path(path, expected, *, delete=False):
    """Pin a local path without following its final reparse point or sharing write/delete access."""
    kernel = cleanup_api()
    access = (0x10000 if delete else 1) | 0x80  # DELETE or READ_DATA/LIST_DIRECTORY, plus READ_ATTRIBUTES
    flags = 0x00200000 | 0x02000000  # OPEN_REPARSE_POINT | BACKUP_SEMANTICS
    handle = kernel.CreateFileW(extended(path), access, 1, None, 3, flags, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        file_id = FileIDInfo()
        if not kernel.GetFileInformationByHandleEx(handle, 18, ct.byref(file_id), ct.sizeof(file_id)):
            raise ct.WinError(ct.get_last_error())
        meta = os.lstat(extended(path))
        if ((file_id.volume, int.from_bytes(file_id.file_id, 'little')) != expected[:2]
                or cleanup_identity(path, meta) != expected):
            raise OSError(t('dialog.err_replaced'))
        yield kernel, handle, meta
    finally:
        kernel.CloseHandle(handle)


def delete_locked(path, identity):
    with locked_path(path, identity, delete=True) as (kernel, handle, meta):
        if getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
            # FileDispositionInfoEx, DELETE | IGNORE_READONLY_ATTRIBUTE. This preserves
            # the attribute of any other hard links to the file.
            info_class, data = 21, wt.DWORD(0x11)
        else:
            info_class, data = 4, ct.c_ubyte(1)  # FileDispositionInfo.DeleteFile
        if not kernel.SetFileInformationByHandle(handle, info_class, ct.byref(data), ct.sizeof(data)):
            raise ct.WinError(ct.get_last_error())
        return meta.st_size


def cleanup_root(path, excluded):
    path = Path(path)
    if not path.is_absolute() or len(path.drive) != 2:
        raise OSError(t('engine.err.need_dir'))
    path = Path(os.path.abspath(path))
    home = Path.home()
    protected = [path.anchor, home, *excluded]
    protected.extend(home / name for name in ('Desktop', 'Documents', 'Downloads', 'Music', 'Pictures', 'Videos'))
    protected.extend(os.environ[key] for key in ('WINDIR', 'LOCALAPPDATA', 'APPDATA', 'ProgramFiles',
                                                 'ProgramFiles(x86)', 'ProgramData') if os.environ.get(key))
    if any(within(other, path) for other in protected) or any(':' in part for part in path.parts[1:]):
        raise OSError(t('engine.err.skip_item', path=path))
    ancestors = []
    for parent in reversed(path.parents):
        meta = os.lstat(extended(parent))
        ancestors.append((parent, cleanup_identity(parent, meta)))
    return path, ancestors


def prepare(target, cancel, excluded=()):
    """Snapshot the exact paths eligible for cleanup before the user confirms."""
    plan = CleanupPlan(target)
    if target.safety == INFO or target.command_only:
        return plan
    if target.key == 'recyclebin':
        plan.recycle_bin = recycle_bin_size()
        plan.size, plan.files = plan.recycle_bin
        return plan
    cutoff = time.time() - target.min_age_days * DAY if target.min_age_days else float('inf')

    def collect(path, meta):
        if cancel.is_set() or any(within(path, folder) for folder in excluded):
            return None
        try:
            identity = cleanup_identity(path, meta)
            if stat.S_ISREG(meta.st_mode):
                if meta.st_mtime > cutoff:
                    return None
                plan.size += meta.st_size
                plan.files += 1
                return CleanupEntry(path.name, identity, None)
            if stat.S_ISDIR(meta.st_mode):
                children = []
                with locked_path(path, identity), os.scandir(extended(path)) as entries:
                    for entry in entries:
                        if cancel.is_set():
                            break
                        child = path / entry.name
                        try:
                            item = collect(child, os.lstat(extended(child)))
                        except OSError as error:
                            plan.errors.append(f'{child} · {error}')
                            continue
                        if item is not None:
                            children.append(item)
                return CleanupEntry(path.name, identity, tuple(children))
        except OSError as error:
            plan.errors.append(f'{path} · {error}')
        return None

    for resolved, _ in resolve(target):
        if cancel.is_set():
            break
        try:
            path, ancestors = cleanup_root(resolved, excluded)
            with ExitStack() as stack:
                for parent, identity in ancestors:
                    stack.enter_context(locked_path(parent, identity))
                root = collect(path, os.lstat(extended(path)))
            if root is not None:
                plan.roots.append((path, ancestors, root))
        except OSError as error:
            plan.errors.append(f'{resolved} · {error}')
    return plan


def clean(plan, cancel, progress, hwnd=None):
    """Execute only the items in a confirmed snapshot."""
    freed = count = 0
    errors = list(plan.errors)
    if cancel.is_set():
        return freed, count, errors
    if plan.recycle_bin is not None:
        before, items = plan.recycle_bin
        if recycle_bin_size() != plan.recycle_bin:
            errors.append(t('dialog.err_replaced'))
        elif items:
            # Windows shows the final confirmation for its managed, all-volumes bin.
            code = ct.windll.shell32.SHEmptyRecycleBinW(hwnd, None, 0)
            if code:
                errors.append(t('cleaners.err.recycle_win', code=code & 0xffffffff))
            after, remaining = recycle_bin_size()
            return max(0, before - after), max(0, items - remaining), errors
        return freed, count, errors

    def remove(path, item, *, root=False):
        nonlocal freed, count
        if cancel.is_set():
            return
        try:
            if item.children is None:
                freed += delete_locked(path, item.identity)
                count += 1
                if count % 200 == 0:
                    progress(str(path), freed)
                return
            with locked_path(path, item.identity):
                for child in item.children:
                    if cancel.is_set():
                        return
                    remove(path / child.name, child)
            if not root and not cancel.is_set():
                try:
                    delete_locked(path, item.identity)
                except OSError as error:
                    if getattr(error, 'winerror', None) != 145:  # A directory with remaining items stays in place.
                        raise
        except OSError as error:
            errors.append(f'{path} · {error}')

    for path, ancestors, root in plan.roots:
        if cancel.is_set():
            break
        try:
            with ExitStack() as stack:
                for parent, identity in ancestors:
                    stack.enter_context(locked_path(parent, identity))
                remove(path, root, root=True)
        except OSError as error:
            errors.append(f'{path} · {error}')
    return freed, count, errors
