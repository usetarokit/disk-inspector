"""Known Windows, browser, developer-tool and AI caches.

Each target can be measured on its own, without a full disk scan, and cleaned with
the tool's own command when one exists. Only the contents of a cache folder are
removed; the folder itself stays so the owning program keeps working.
"""

import ctypes as ct
import glob
import os
import shutil
import stat
import subprocess
import time
from ctypes import wintypes as wt
from dataclasses import dataclass, field

SAFE, COST, INFO = 'safe', 'cost', 'info'
SAFETY_LABELS = {SAFE: '安全', COST: '有重建成本', INFO: '僅供查看'}
REPARSE = 0x400
OFFLINE = 0x1000 | 0x40000 | 0x400000
CLOUD_TAG, CLOUD_TAG_MASK = 0x9000001A, 0xFFFF0FFF  # IO_REPARSE_TAG_CLOUD and CLOUD_1..F
NO_WINDOW = 0x08000000
DAY = 86400


@dataclass(frozen=True)
class Target:
    key: str
    group: str
    name: str
    paths: tuple
    safety: str
    note: str
    command: tuple = ()
    command_only: bool = False
    min_age_days: float = 0
    admin: bool = False
    processes: tuple = ()

    def method(self):
        if self.key == 'recyclebin':
            return '清空資源回收筒'
        if self.safety == INFO:
            return '手動處理'
        age = f'（{self.min_age_days:g} 天前的檔案）' if self.min_age_days else ''
        if self.command:
            fallback = '' if self.command_only else '，沒有此指令時直接刪除內容'
            return f'執行 {" ".join(self.command)}{fallback}'
        return f'刪除內容{age}'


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


GROUPS = ('Windows 系統', '瀏覽器', 'Office 與 Teams', '套件管理器', 'IDE 與編輯器', 'AI 與模型', '容器與虛擬機')

CATALOG = (
    # Windows
    Target('user_temp', 'Windows 系統', '使用者暫存檔', (r'%TEMP%',), SAFE,
           '程式執行時留下的暫存檔。只刪 24 小時前且沒有被鎖定的檔案，等同 Windows 儲存空間感知的做法。',
           min_age_days=1),
    Target('windows_temp', 'Windows 系統', 'Windows 暫存檔', (rf'{W}\Temp',), SAFE,
           '系統服務與安裝程式的暫存。只刪 7 天前的檔案。', min_age_days=7, admin=True),
    Target('wu_download', 'Windows 系統', 'Windows Update 下載快取', (rf'{W}\SoftwareDistribution\Download',), SAFE,
           '已安裝更新的下載檔。只刪 10 天前的檔案，避免影響正在下載或等待重新開機的更新。',
           min_age_days=10, admin=True),
    Target('delivery_opt', 'Windows 系統', '傳遞最佳化快取',
           (rf'{W}\ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache',),
           SAFE, '與其他電腦分享更新用的快取。使用 Windows 內建指令清除。',
           command=('powershell', '-NoProfile', '-Command', 'Delete-DeliveryOptimizationCache -Force'), admin=True),
    Target('user_dumps', 'Windows 系統', '程式當機傾印與錯誤報告',
           (rf'{L}\CrashDumps', rf'{L}\Microsoft\Windows\WER\ReportArchive', rf'{L}\Microsoft\Windows\WER\ReportQueue'),
           SAFE, '程式當機時產生的 .dmp 與錯誤報告。除非正在除錯，否則不需要保留。'),
    Target('system_dumps', 'Windows 系統', '系統當機傾印與錯誤報告',
           (rf'{W}\Minidump', rf'{W}\MEMORY.DMP', rf'{W}\LiveKernelReports',
            rf'{P}\Microsoft\Windows\WER\ReportArchive', rf'{P}\Microsoft\Windows\WER\ReportQueue'),
           SAFE, '藍色畫面或驅動程式錯誤的傾印。需要分析當機原因時才保留。', admin=True),
    Target('thumbcache', 'Windows 系統', '縮圖快取', (rf'{L}\Microsoft\Windows\Explorer\thumbcache_*.db',
                                                   rf'{L}\Microsoft\Windows\Explorer\iconcache_*.db'),
           SAFE, '檔案總管的縮圖。總管會鎖定使用中的檔案，那些會略過。'),
    Target('shader_cache', 'Windows 系統', 'DirectX／顯示卡著色器快取',
           (rf'{L}\D3DSCache', rf'{L}\NVIDIA\DXCache', rf'{L}\NVIDIA\GLCache', rf'{L}\AMD\DxCache',
            rf'{L}\AMD\DxcCache', rf'{L}\AMD\GLCache', rf'{L}\Intel\ShaderCache', rf'{L}Low\NVIDIA\PerDriverVersion\DXCache'),
           SAFE, '遊戲與繪圖程式編譯過的著色器。清除後第一次開啟可能稍微卡頓。'),
    Target('recyclebin', 'Windows 系統', '資源回收筒', (), COST,
           '清空後檔案無法再從資源回收筒復原。勾選前請確認裡面沒有需要的檔案。'),
    Target('windows_old', 'Windows 系統', '舊版 Windows 安裝（Windows.old）', (r'%SystemDrive%\Windows.old',), INFO,
           '升級前的系統備份。請到「設定 → 系統 → 儲存空間 → 暫存檔 → 舊版 Windows 安裝」移除。'),
    Target('hiberfil', 'Windows 系統', '休眠檔（hiberfil.sys）', (r'%SystemDrive%\hiberfil.sys',), INFO,
           '不用休眠功能時，可用管理員終端機執行 powercfg /h off 移除；會一併停用快速啟動。'),

    # Browsers
    Target('chrome', '瀏覽器', 'Google Chrome 快取', chromium(r'Google\Chrome'), SAFE,
           '網頁與程式碼快取，不含 Cookie、密碼和歷史記錄。請先關閉 Chrome。', processes=('chrome.exe',)),
    Target('edge', '瀏覽器', 'Microsoft Edge 快取', chromium(r'Microsoft\Edge'), SAFE,
           '網頁與程式碼快取，不含 Cookie、密碼和歷史記錄。請先關閉 Edge。', processes=('msedge.exe',)),
    Target('brave', '瀏覽器', 'Brave 快取', chromium(r'BraveSoftware\Brave-Browser'), SAFE,
           '網頁與程式碼快取，不含 Cookie、密碼和歷史記錄。請先關閉 Brave。', processes=('brave.exe',)),
    Target('firefox', '瀏覽器', 'Firefox 快取', (rf'{L}\Mozilla\Firefox\Profiles\*\cache2',), SAFE,
           '網頁快取，不含 Cookie、密碼和歷史記錄。請先關閉 Firefox。', processes=('firefox.exe',)),

    # Office and Teams
    Target('office_updates', 'Office 與 Teams', 'Office 更新下載檔',
           (r'%ProgramFiles%\Microsoft Office\Updates\Download', r'%ProgramFiles(x86)%\Microsoft Office\Updates\Download'), SAFE,
           'Office（Click-to-Run）已下載的更新檔。只刪 10 天前的，避免影響正在進行的更新；Office 需要時會再下載。',
           min_age_days=10, admin=True),
    Target('office_addins', 'Office 與 Teams', 'Office 增益集快取', (rf'{L}\Microsoft\Office\16.0\Wef',), SAFE,
           'Word、Excel、Outlook 網頁增益集的快取，下次開啟會重新下載。請先關閉 Office。',
           processes=('WINWORD.EXE', 'EXCEL.EXE', 'POWERPNT.EXE', 'OUTLOOK.EXE')),
    Target('outlook_attachments', 'Office 與 Teams', 'Outlook 附件暫存', (rf'{L}\Microsoft\Windows\INetCache\Content.Outlook',), SAFE,
           '在 Outlook 直接開啟附件時留下的暫存副本，信件裡的附件不受影響。請先關閉 Outlook。',
           processes=('OUTLOOK.EXE',)),
    Target('office_filecache', 'Office 與 Teams', 'Office 文件快取（OneDrive／SharePoint）',
           (rf'{L}\Microsoft\Office\16.0\OfficeFileCache',), COST,
           '開過的雲端文件的本機副本。清除前請確認所有文件都已上傳完成（Office「檔案 → 資訊」沒有待上傳），清除後開啟會重新下載。',
           processes=('WINWORD.EXE', 'EXCEL.EXE', 'POWERPNT.EXE', 'OUTLOOK.EXE', 'ONENOTE.EXE')),
    Target('teams', 'Office 與 Teams', 'Microsoft Teams 快取',
           (rf'{L}\Packages\MSTeams_8wekyb3d8bbwe\LocalCache\Microsoft\MSTeams', rf'{R}\Microsoft\Teams\Cache',
            rf'{R}\Microsoft\Teams\Code Cache', rf'{R}\Microsoft\Teams\GPUCache', rf'{R}\Microsoft\Teams\Service Worker\CacheStorage'),
           COST, 'Microsoft 建議的 Teams 疑難排解方式。聊天記錄存在雲端不受影響，但可能要重新登入、背景和設定會重設。請先結束 Teams。',
           processes=('ms-teams.exe', 'Teams.exe')),
    Target('outlook_ost', 'Office 與 Teams', 'Outlook 離線信箱（.ost）', (rf'{L}\Microsoft\Outlook\*.ost',), INFO,
           '信箱的離線副本，刪了會整個重新同步。要縮小請在 Outlook「帳戶設定 → 變更 → 離線保留郵件」調短期間（例如 1 年）。'),

    # Package managers
    Target('npm', '套件管理器', 'npm 快取', (rf'{L}\npm-cache\_cacache', rf'{L}\npm-cache\_npx', rf'{L}\npm-cache\_logs'), SAFE,
           '下載過的套件壓縮檔。下次安裝時會重新下載。', command=('npm', 'cache', 'clean', '--force')),
    Target('yarn', '套件管理器', 'Yarn 快取', (rf'{L}\Yarn\Cache', rf'{L}\Yarn\Berry\cache'), SAFE,
           '下載過的套件。下次安裝時會重新下載。', command=('yarn', 'cache', 'clean')),
    Target('pnpm', '套件管理器', 'pnpm 套件庫（只清未被引用的套件）', (rf'{L}\pnpm\store', rf'{L}\pnpm-store'), SAFE,
           'pnpm 用硬連結共用套件，直接刪除會讓專案失去套件。這裡只執行 pnpm store prune，移除沒有專案在用的部分；大小顯示整個套件庫。',
           command=('pnpm', 'store', 'prune'), command_only=True),
    Target('bun', '套件管理器', 'Bun 快取', (rf'{U}\.bun\install\cache',), SAFE,
           '下載過的套件。下次安裝時會重新下載。', command=('bun', 'pm', 'cache', 'rm')),
    Target('pip', '套件管理器', 'pip 快取', (rf'{L}\pip\Cache', rf'{L}\pip\cache'), SAFE,
           '下載與建置過的 wheel。下次安裝時會重新下載。', command=('pip', 'cache', 'purge')),
    Target('uv', '套件管理器', 'uv 快取', (rf'{L}\uv\cache',), SAFE,
           'uv 下載與建置過的套件。使用中的虛擬環境不受影響。', command=('uv', 'cache', 'clean')),
    Target('poetry', '套件管理器', 'Poetry 快取', (rf'{L}\pypoetry\Cache',), SAFE, '下載過的套件與 metadata。'),
    Target('conda', '套件管理器', 'Conda 套件快取',
           (rf'{U}\anaconda3\pkgs', rf'{U}\miniconda3\pkgs', rf'{U}\miniforge3\pkgs', rf'{U}\mambaforge\pkgs',
            rf'{U}\.conda\pkgs', rf'{P}\anaconda3\pkgs', rf'{P}\miniconda3\pkgs'), SAFE,
           '使用 conda clean --all 移除未使用的套件與壓縮檔，環境不受影響。',
           command=('conda', 'clean', '--all', '-y'), command_only=True),
    Target('nuget_http', '套件管理器', 'NuGet HTTP 快取', (rf'{L}\NuGet\v3-cache', rf'{L}\NuGet\plugins-cache',
                                                       rf'{L}\Temp\NuGetScratch'), SAFE,
           'NuGet 下載過的索引與套件。', command=('dotnet', 'nuget', 'locals', 'http-cache', '--clear')),
    Target('nuget_packages', '套件管理器', 'NuGet 全域套件', (rf'{U}\.nuget\packages',), COST,
           '所有 .NET 專案共用的套件。清除後每個專案都要重新 restore，請先關閉 Visual Studio 和 Rider。',
           command=('dotnet', 'nuget', 'locals', 'global-packages', '--clear'), processes=('devenv.exe', 'rider64.exe')),
    Target('gradle', '套件管理器', 'Gradle 快取與 Wrapper', (rf'{U}\.gradle\caches', rf'{U}\.gradle\wrapper\dists'), COST,
           '依賴與 Gradle 發行版。清除後第一次建置會重新下載。請先停止 Gradle daemon（gradle --stop）。',
           processes=('java.exe', 'studio64.exe', 'idea64.exe')),
    Target('maven', '套件管理器', 'Maven 本機儲存庫', (rf'{U}\.m2\repository',), COST,
           '所有 Maven 專案的依賴。清除後會重新下載，離線時無法建置。'),
    Target('cargo', '套件管理器', 'Cargo 套件快取', (rf'{U}\.cargo\registry\cache', rf'{U}\.cargo\registry\src',
                                                  rf'{U}\.cargo\git\checkouts'), SAFE,
           'crates.io 下載檔與解壓後的原始碼。已安裝的工具不受影響。'),
    Target('go_build', '套件管理器', 'Go 建置快取', (rf'{L}\go-build',), SAFE,
           '編譯結果快取。下次建置會重新編譯。', command=('go', 'clean', '-cache')),
    Target('go_mod', '套件管理器', 'Go 模組快取', (rf'{U}\go\pkg\mod',), COST,
           '所有 Go 模組的原始碼。清除後會重新下載。', command=('go', 'clean', '-modcache')),
    Target('pub', '套件管理器', 'Dart／Flutter pub 快取', (rf'{L}\Pub\Cache',), COST,
           'Flutter 與 Dart 套件。清除後每個專案要重新 pub get。', command=('dart', 'pub', 'cache', 'clean', '-f')),
    Target('composer', '套件管理器', 'Composer 快取', (rf'{L}\Composer',), SAFE, 'PHP 套件下載快取。',
           command=('composer', 'clear-cache')),
    Target('deno', '套件管理器', 'Deno 快取', (rf'{L}\deno',), SAFE, '遠端模組與編譯快取。'),
    Target('vcpkg', '套件管理器', 'vcpkg 二進位快取', (rf'{L}\vcpkg\archives', rf'{L}\vcpkg\downloads'), SAFE,
           '建置過的 C/C++ 套件。下次會重新編譯或下載。'),
    Target('sccache', '套件管理器', 'sccache 編譯快取', (rf'{L}\Mozilla\sccache\cache',), SAFE, 'Rust／C++ 共用編譯快取。'),
    Target('node_gyp', '套件管理器', 'node-gyp／Electron 下載快取',
           (rf'{L}\node-gyp\Cache', rf'{L}\electron\Cache', rf'{L}\electron-builder\Cache'), SAFE,
           'Node 標頭檔與 Electron 執行檔下載。'),
    Target('playwright', '套件管理器', 'Playwright／Puppeteer／Cypress 瀏覽器',
           (rf'{L}\ms-playwright', rf'{U}\.cache\puppeteer', rf'{L}\Cypress\Cache'), COST,
           '測試用瀏覽器。清除後要重新執行 npx playwright install 等指令。'),

    # IDEs
    Target('vscode', 'IDE 與編輯器', 'VS Code 快取與記錄', electron_app('Code') + electron_app('Code - Insiders'), SAFE,
           '編輯器的快取、擴充套件安裝檔和記錄，不含設定與擴充套件。請先關閉 VS Code。',
           processes=('Code.exe', 'Code - Insiders.exe')),
    Target('cursor', 'IDE 與編輯器', 'Cursor／Windsurf 快取與記錄', electron_app('Cursor') + electron_app('Windsurf'), SAFE,
           '編輯器的快取、擴充套件安裝檔和記錄，不含設定與擴充套件。請先關閉編輯器。',
           processes=('Cursor.exe', 'Windsurf.exe')),
    Target('vscode_workspaces', 'IDE 與編輯器', 'VS Code 系列：60 天未開的工作區狀態',
           (rf'{R}\Code\User\workspaceStorage', rf'{R}\Cursor\User\workspaceStorage', rf'{R}\Windsurf\User\workspaceStorage'),
           COST, '每個開過的資料夾都會留一份狀態（部分擴充套件的索引很大）。只刪 60 天沒更新的，會失去那些專案的開啟分頁等狀態。',
           min_age_days=60, processes=('Code.exe', 'Cursor.exe', 'Windsurf.exe')),
    Target('vs_cache', 'IDE 與編輯器', 'Visual Studio 元件快取',
           (rf'{L}\Microsoft\VisualStudio\*\ComponentModelCache', rf'{L}\Microsoft\VSApplicationInsights',
            rf'{L}\Microsoft\VisualStudio\*\Designer\ShadowCache'), SAFE,
           'MEF 元件與設計工具快取，Visual Studio 啟動時重建。請先關閉 Visual Studio。', processes=('devenv.exe',)),
    Target('vs_packages', 'IDE 與編輯器', 'Visual Studio 安裝套件快取', (rf'{P}\Microsoft\VisualStudio\Packages',), COST,
           'Visual Studio Installer 修復與更新用的安裝檔。清除後修復或修改時會重新下載。', admin=True),
    Target('jetbrains', 'IDE 與編輯器', 'JetBrains IDE 快取與記錄', (rf'{L}\JetBrains\*\caches', rf'{L}\JetBrains\*\log',
                                                                rf'{L}\Google\AndroidStudio*\caches'), SAFE,
           '等同 File → Invalidate Caches。請先關閉 IDE，下次開啟會重新建立索引。', processes=JETBRAINS),
    Target('android_avd', 'IDE 與編輯器', 'Android 模擬器與系統映像', (rf'{U}\.android\avd', rf'{L}\Android\Sdk\system-images'), INFO,
           '請從 Android Studio 的 Device Manager 與 SDK Manager 刪除不用的模擬器和映像。'),

    # AI
    Target('hf_hub', 'AI 與模型', 'Hugging Face 模型快取', (rf'{U}\.cache\huggingface\hub', r'%HF_HOME%\hub'), COST,
           '下載過的模型與資料集。清除後要重新下載，可能很大。可用 huggingface-cli delete-cache 逐一挑選。'),
    Target('hf_xet', 'AI 與模型', 'Hugging Face Xet 傳輸快取', (rf'{U}\.cache\huggingface\xet', r'%HF_HOME%\xet'), SAFE,
           '下載時的分塊快取，模型本體在 hub 資料夾。'),
    Target('torch', 'AI 與模型', 'PyTorch Hub 與權重快取', (rf'{U}\.cache\torch', r'%TORCH_HOME%'), COST,
           'torchvision 等下載的預訓練權重。清除後要重新下載。'),
    Target('ml_compile', 'AI 與模型', 'Triton／CUDA 編譯快取', (rf'{U}\.triton\cache', rf'{R}\NVIDIA\ComputeCache',
                                                          rf'{L}\torch_extensions', r'%TEMP%\torchinductor_*'), SAFE,
           'GPU kernel 編譯結果。下次執行時重新編譯，第一次會比較慢。'),
    Target('ollama', 'AI 與模型', 'Ollama 模型', (rf'{U}\.ollama\models', r'%OLLAMA_MODELS%'), INFO,
           '請用 ollama list 查看，再用 ollama rm <模型> 移除不用的模型。'),
    Target('lmstudio', 'AI 與模型', 'LM Studio 模型', (rf'{U}\.lmstudio\models', rf'{U}\.cache\lm-studio\models'), INFO,
           '請在 LM Studio 的 My Models 頁面刪除不用的模型。'),

    # Containers
    Target('docker', '容器與虛擬機', 'Docker Desktop 虛擬磁碟',
           (rf'{L}\Docker\wsl\disk\docker_data.vhdx', rf'{L}\Docker\wsl\data\ext4.vhdx', rf'{L}\Docker\wsl\main\ext4.vhdx'), INFO,
           '映像、容器和建置快取都在這個虛擬磁碟。先用 docker system df 查看，再用 docker builder prune 或 docker image prune 清理；'
           '虛擬磁碟不會自動縮小，需要在 Docker Desktop 的 Troubleshoot → Clean / Purge data 或用 Optimize-VHD 壓縮。'),
    Target('wsl', '容器與虛擬機', 'WSL 發行版虛擬磁碟', (rf'{L}\Packages\*\LocalState\ext4.vhdx', rf'{L}\wsl\*\ext4.vhdx'), INFO,
           '在發行版內清理後，可執行 wsl --manage <發行版> --set-sparse true 讓虛擬磁碟自動歸還空間。'),
)
BY_KEY = {target.key: target for target in CATALOG}


def is_admin():
    try:
        return bool(ct.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


def relaunch_as_admin(script):
    executable = sys_executable()
    result = ct.windll.shell32.ShellExecuteW(None, 'runas', executable, f'"{script}"', None, 1)
    return result > 32


def sys_executable():
    import sys
    executable = sys.executable
    windowed = os.path.join(os.path.dirname(executable), 'pythonw.exe')
    return windowed if os.path.isfile(windowed) else executable


def running_processes():
    try:
        output = subprocess.run(['tasklist', '/FO', 'CSV', '/NH'], capture_output=True, text=True,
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


def resolve(target):
    """Existing files or folders for a target, without links and duplicates."""
    found = {}
    for pattern in target.paths:
        expanded = os.path.expandvars(pattern)
        if '%' in expanded:
            continue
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
        result.tool = shutil.which(target.command[0])
    if target.key == 'recyclebin':
        result.size, result.files = recycle_bin_size()
        result.eligible = result.size
        result.roots = ['shell:RecycleBinFolder'] if result.size else []
        return result
    cutoff = time.time() - target.min_age_days * DAY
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


def can_clean(target, measured, admin):
    """Return None when the target may be cleaned, otherwise the reason it may not."""
    if target.safety == INFO:
        return '僅供查看，請依說明手動處理'
    if target.admin and not admin:
        return '需要以系統管理員身分執行'
    if not measured or (not measured.eligible and target.key != 'recyclebin'):
        return '沒有可清理的內容'
    if target.key == 'recyclebin' and not measured.size:
        return '資源回收筒是空的'
    if target.command_only and not measured.tool:
        return f'找不到 {target.command[0]} 指令'
    return None


def remove_file(path, meta):
    if getattr(meta, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_READONLY:
        os.chmod(path, stat.S_IWRITE)
    os.remove(path)


def delete_contents(root, cutoff, cancel, excluded, errors, progress):
    """Delete files older than cutoff below root, then remove folders left empty. Keep root."""
    freed = count = 0
    folders = []
    stack = [extended(root)]
    while stack and not cancel.is_set():
        folder = stack.pop()
        folders.append(folder)
        try:
            with os.scandir(folder) as entries:
                listing = list(entries)
        except OSError as error:
            errors.append(f'{plain_path(folder)} · {error.strerror or error}')
            continue
        for entry in listing:
            if cancel.is_set():
                break
            plain = plain_path(entry.path)
            if excluded and any(within(plain, other) for other in excluded):
                continue
            try:
                meta = entry.stat(follow_symlinks=False)
                if unsafe(meta):
                    continue
                if stat.S_ISDIR(meta.st_mode):
                    stack.append(entry.path)
                elif stat.S_ISREG(meta.st_mode) and meta.st_mtime <= cutoff:
                    remove_file(entry.path, meta)
                    freed += meta.st_size
                    count += 1
                    if count % 200 == 0:
                        progress(plain, freed)
            except PermissionError:
                errors.append(f'{plain} · 使用中或沒有權限')
            except OSError as error:
                errors.append(f'{plain} · {error.strerror or error}')
    for folder in reversed(folders[1:]):
        try:
            os.rmdir(folder)
        except OSError:
            pass
    return freed, count


def run_command(target, tool):
    command = [tool, *target.command[1:]]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=900,
                               creationflags=NO_WINDOW, errors='replace')
    if completed.returncode:
        message = (completed.stderr or completed.stdout).strip().splitlines()
        raise OSError(f'{" ".join(target.command)} 結束代碼 {completed.returncode}'
                      + (f'：{message[-1]}' if message else ''))


def clean(target, cancel, progress, excluded=(), hwnd=None):
    """Clean one target. Returns (freed bytes, removed files, errors)."""
    errors = []
    if target.key == 'recyclebin':
        before, items = recycle_bin_size()
        code = ct.windll.shell32.SHEmptyRecycleBinW(hwnd, None, 0x1 | 0x2 | 0x4)
        if code not in (0, -2147418113):  # S_OK, E_UNEXPECTED when already empty
            errors.append(f'資源回收筒 · Windows 錯誤 0x{code & 0xffffffff:08X}')
        after, _ = recycle_bin_size()
        return max(0, before - after), items, errors
    tool = shutil.which(target.command[0]) if target.command else None
    if tool:
        before = measure(target, cancel, excluded=excluded).size
        try:
            run_command(target, tool)
        except (OSError, subprocess.SubprocessError) as error:
            errors.append(str(error))
        after = measure(target, cancel, excluded=excluded).size
        return max(0, before - after), 0, errors
    if target.command_only:
        return 0, 0, [f'找不到 {target.command[0]} 指令']
    cutoff = time.time() - target.min_age_days * DAY
    freed = count = 0
    for path, meta in resolve(target):
        if cancel.is_set():
            break
        if stat.S_ISREG(meta.st_mode):
            try:
                if meta.st_mtime <= cutoff:
                    remove_file(extended(path), meta)
                    freed += meta.st_size
                    count += 1
            except OSError as error:
                errors.append(f'{path} · {error.strerror or error}')
            continue
        done, removed = delete_contents(path, cutoff, cancel, excluded, errors, progress)
        freed += done
        count += removed
    return freed, count, errors
