"""Say what a file is and whether it can be deleted.

Every file gets one of three verdicts:
  GREEN  可刪除 — rebuildable cache, dump, build output or old download
  AMBER  看情況 — the user's own data, models or archives: their call
  RED    不能刪 — system, installed programs, VM disks or a dependency that breaks if one file goes
Folder-level facts are cached so a multi-million-file scan stays fast.
"""

import os
import time
from functools import lru_cache
from pathlib import Path

import cleaners
import windows

GREEN, AMBER, RED = '可刪除', '看情況', '不能刪'
LEVEL = {GREEN: 'green', AMBER: 'amber', RED: 'red'}
DAY = 86400
GIB = 1024 ** 3

FILE_TYPES = {
    '影片': 'mp4 mkv mov avi wmv m4v webm mts m2ts ts mpg mpeg flv',
    '照片與設計': 'jpg jpeg png gif webp heic heif tiff raw dng cr2 nef arw psd psb ai svg',
    '音訊': 'mp3 wav flac aac m4a ogg opus aiff',
    '壓縮檔': 'zip rar 7z tar gz bz2 xz zst tgz',
    '安裝程式與映像': 'iso img msi msix msixbundle appx exe cab',
    '虛擬機與容器': 'vhd vhdx vmdk vdi qcow qcow2 ova ovf avhdx',
    '備份與郵件': 'bak backup tib wim esd pst ost bkf',
    '資料庫與資料集': 'db sqlite sqlite3 mdb accdb ldf mdf sql parquet h5 feather csv arrow npy npz',
    '文件': 'pdf doc docx ppt pptx xls xlsx txt md rtf odt epub',
    '程式與專案': 'py js ts tsx c cpp cs rs go json ipynb sln blend prproj aep drp',
    '模型與資源': 'gguf safetensors sft pt onnx ckpt pth pak bundle asset unitypackage',
    '日誌與傾印': 'log dmp mdmp etl hdmp',
}
EXTENSIONS = {f'.{ext}': kind for kind, extensions in FILE_TYPES.items() for ext in extensions.split()}
MEDIA = {'影片', '照片與設計', '音訊', '文件'}
MODEL_EXT = {'.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.gguf', '.onnx', '.bin', '.ggml'}
BUILD_EXT = {'.obj', '.o', '.pdb', '.ilk', '.pch', '.ipch', '.tlog', '.idb', '.iobj', '.ipdb', '.exp', '.lastbuildstate'}
COMFY_CATEGORIES = {
    'checkpoints': 'Checkpoint 大模型', 'loras': 'LoRA', 'lora': 'LoRA', 'vae': 'VAE', 'clip': 'CLIP 文字編碼器',
    'text_encoders': '文字編碼器', 'unet': 'UNet', 'diffusion_models': '擴散模型', 'controlnet': 'ControlNet',
    'upscale_models': '放大模型', 'embeddings': 'Embedding', 'clip_vision': 'CLIP Vision', 'ipadapter': 'IP-Adapter',
    'style_models': '風格模型', 'hypernetworks': 'Hypernetwork', 'animatediff_models': 'AnimateDiff',
    'insightface': 'InsightFace', 'facerestore_models': '臉部修復', 'sams': 'SAM 分割', 'ultralytics': 'YOLO 偵測',
    'llm': 'LLM', 'stablediffusion': 'Stable Diffusion', 'lycoris': 'LyCORIS', 'gligen': 'GLIGEN',
    'photomaker': 'PhotoMaker', 'model_patches': '模型補丁', 'latent_upscale_models': 'Latent 放大',
}
SYSTEM_FILES = {
    'pagefile.sys': ('Windows 分頁檔', '虛擬記憶體，由 Windows 管理。要縮小請到「系統 → 進階系統設定 → 效能 → 虛擬記憶體」。'),
    'swapfile.sys': ('Windows 交換檔', 'UWP 應用程式的虛擬記憶體，由 Windows 管理。'),
    'hiberfil.sys': ('Windows 休眠檔', '不用休眠時，以管理員執行 powercfg /h off 會自動移除（同時停用快速啟動）。'),
    'memory.dmp': ('系統當機傾印', None),
}
GAMES = (('steamapps', 'Steam 遊戲'), ('epic games', 'Epic 遊戲'), ('xboxgames', 'Xbox 遊戲'),
         ('riot games', 'Riot 遊戲'), ('gog galaxy', 'GOG 遊戲'), ('ea games', 'EA 遊戲'),
         ('ubisoft game launcher', 'Ubisoft 遊戲'), ('battle.net', 'Battle.net 遊戲'), ('hoyoplay', 'HoYoPlay 遊戲'))
DEPENDENCIES = {'node_modules': 'Node 套件', 'site-packages': 'Python 套件', '.git': 'Git 儲存庫',
                '.venv': 'Python 虛擬環境', 'venv': 'Python 虛擬環境', 'vendor': '專案依賴'}
CLOUD = ('onedrive', 'dropbox', 'icloud', 'google drive', 'googledrive', 'box')


def normal(path):
    return os.path.normcase(os.path.abspath(path))


def within(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class Judge:
    def __init__(self):
        env = os.environ
        home = Path.home()
        self.now = time.time()
        self.windows = normal(env.get('WINDIR', r'C:\Windows'))
        self.red_roots = [(normal(env[key]), label) for key, label in (
            ('WINDIR', 'Windows 系統檔'), ('ProgramFiles', '已安裝程式'), ('ProgramFiles(x86)', '已安裝程式'),
            ('ProgramW6432', '已安裝程式')) if env.get(key)]
        local = normal(env.get('LOCALAPPDATA') or home / 'AppData' / 'Local')
        self.red_roots += [(os.path.join(local, 'programs'), '已安裝程式（使用者）'),
                           (os.path.join(local, 'microsoft', 'windowsapps'), 'Microsoft Store 應用程式'),
                           (os.path.join(local, 'packages'), 'Microsoft Store 應用程式資料')]
        self.program_data = normal(env.get('ProgramData', r'C:\ProgramData'))
        self.appdata = normal(home / 'AppData')
        self.personal = {normal(home / name): label for name, label in (
            ('Documents', '文件資料夾'), ('Desktop', '桌面'), ('Videos', '影片資料夾'), ('Pictures', '圖片資料夾'),
            ('Music', '音樂資料夾'), ('Downloads', '下載資料夾'))}
        # Downloads is often moved to another drive (for example D:\Download).
        self.personal = {normal(windows.downloads_folder()): '下載資料夾', **self.personal}
        self.green_roots, self.amber_roots = [], []
        for target in cleaners.CATALOG:
            if target.safety == cleaners.INFO or target.key == 'recyclebin':
                continue
            bucket = self.green_roots if target.safety == cleaners.SAFE else self.amber_roots
            for path, _ in cleaners.resolve(target):
                bucket.append((normal(path), target))
        self.folder = lru_cache(maxsize=4096)(self._folder)

    def _folder(self, folder):
        """Facts about a folder that are the same for every file inside it."""
        location = normal(folder)
        original = Path(folder).parts
        parts = tuple(part.lower() for part in Path(location).parts[1:])
        info = {'parts': parts}
        for root, target in self.green_roots:
            if within(location, root):
                info['cache'] = (GREEN, target)
                break
        else:
            for root, target in self.amber_roots:
                if within(location, root):
                    info['cache'] = (AMBER, target)
                    break
        for root, label in self.red_roots:
            if within(location, root):
                info['red'] = label
                break
        if 'red' not in info and within(location, self.program_data):
            info['red'] = '程式共用資料（ProgramData）'
        if 'red' not in info and within(location, self.appdata):
            info['appdata'] = True
        for root, label in self.personal.items():
            if within(location, root):
                info['personal'] = label
                break
        info['cloud'] = any(part.startswith(CLOUD) for part in parts)
        for index, part in enumerate(parts):
            if part in DEPENDENCIES and 'dependency' not in info:
                info['dependency'] = DEPENDENCIES[part]
            for marker, label in GAMES:
                if part == marker and 'game' not in info:
                    # original[0] is the drive, so a part at index i is original[i + 1].
                    skip = 2 if marker == 'steamapps' and parts[index + 1:index + 2] == ('common',) else 1
                    position = index + 1 + skip
                    title = original[position] if position < len(original) else ''
                    info['game'] = f'{label}：{title}' if title else label
            if part == 'hub' and index and parts[index - 1] == 'huggingface' and len(parts) > index + 1:
                repo = parts[index + 1]
                if repo.startswith(('models--', 'datasets--', 'spaces--')):
                    kind, _, name = original[index + 2].partition('--')
                    info['hf'] = ('資料集' if kind == 'datasets' else '模型', name.replace('--', '/'))
            if part == 'models' and len(parts) > index + 1 and parts[index + 1] in COMFY_CATEGORIES:
                info['model_category'] = COMFY_CATEGORIES[parts[index + 1]]
            if part.startswith('comfyui') and len(parts) > index + 1:
                if parts[index + 1] == 'temp':
                    info['comfy'] = 'temp'
                elif parts[index + 1] == 'output':
                    info['comfy'] = 'output'
            if part in ('obj', 'target', 'build', 'cmake-build-debug', 'cmake-build-release', '.next', 'dist'):
                info.setdefault('build', part)
            if part in ('__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.ipynb_checkpoints'):
                info['pycache'] = part
            if part in ('.ollama', 'ollama') and 'blobs' in parts[index:]:
                info['ollama'] = True
            if part in ('.lmstudio', 'lm-studio', 'lmstudio-community'):
                info['lmstudio'] = True
        return info

    def judge(self, path, meta, folder=None, name=None, ext=None):
        """Return (kind, what, verdict, reason)."""
        path = os.fspath(path)
        name = name or os.path.basename(path)
        lower = name.lower()
        ext = os.path.splitext(lower)[1] if ext is None else ext
        kind = EXTENSIONS.get(ext, '其他檔案')
        info = self.folder(folder or os.path.dirname(path))
        parts = info['parts']
        age = (self.now - meta.st_mtime) / DAY
        size = meta.st_size

        if lower in SYSTEM_FILES and len(parts) <= 1:
            what, reason = SYSTEM_FILES[lower]
            if lower == 'memory.dmp':
                return '日誌與傾印', what, GREEN, '藍色畫面時寫入的完整記憶體傾印。不需要分析當機原因就可以刪（需管理員），或用一鍵清理。'
            return '系統檔', what, RED, reason
        if ext in ('.vhdx', '.vhd', '.avhdx') and 'docker' in parts:
            return kind, 'Docker Desktop 虛擬磁碟', RED, '映像和容器都在裡面，直接刪會失去全部 Docker 資料。用 docker system prune 清理後再壓縮磁碟。'
        if ext in ('.vhdx', '.vhd') and lower == 'ext4.vhdx':
            return kind, 'WSL Linux 虛擬磁碟', RED, '整個 Linux 發行版都在裡面。不用的發行版請以 wsl --unregister <名稱> 移除。'
        if kind == '虛擬機與容器':
            return kind, '虛擬機磁碟', RED, '虛擬機的整顆硬碟。請從 Hyper-V／VirtualBox／VMware 刪除整台虛擬機，不要單獨刪檔。'
        if ext in ('.pst', '.ost'):
            return kind, 'Outlook 郵件資料', RED if ext == '.pst' else AMBER, (
                'Outlook 的郵件封存，刪了郵件就沒了。' if ext == '.pst' else
                'Outlook 的離線快取，關閉 Outlook 後可刪，重開會重新同步（大信箱要很久）。')

        if 'hf' in info:
            kind_label, repo = info['hf']
            return '模型與資源', f'Hugging Face {kind_label}：{repo}', AMBER, (
                f'{repo} 的下載快取。刪了下次使用會重新下載；不再用這個{kind_label}就刪整個資料夾（「AI 模型」頁）。')
        if info.get('ollama'):
            return '模型與資源', 'Ollama 模型資料', AMBER, '請用 ollama list／ollama rm 移除模型，不要直接刪 blobs（「AI 模型」頁可代為執行）。'
        if 'cache' in info:
            verdict, target = info['cache']
            if verdict == GREEN:
                return '暫存與快取', target.name, GREEN, f'{target.note} 可在「一鍵清理」整批清。'
            return '暫存與快取', target.name, AMBER, f'{target.note} 可在「一鍵清理」整批清。'
        if info.get('comfy') == 'temp':
            return kind, 'ComfyUI 暫存預覽', GREEN, 'ComfyUI 產生的暫時預覽，關閉 ComfyUI 後可刪。'
        if info.get('comfy') == 'output':
            return kind, 'ComfyUI 輸出作品', AMBER, 'ComfyUI 產生的圖片或影片，可能是你的作品。'
        if 'model_category' in info and (ext in MODEL_EXT or kind == '模型與資源'):
            return '模型與資源', f'AI 模型（{info["model_category"]}）', AMBER, (
                '圖像生成用的模型。可到「ComfyUI 模型」頁核對有沒有工作流在用，再決定是否刪。')
        if info.get('lmstudio') and ext in MODEL_EXT:
            return '模型與資源', 'LM Studio 模型', AMBER, '請在 LM Studio 的 My Models 刪除。'
        if 'pycache' in info or ext in ('.pyc', '.pyo'):
            return '程式與專案', 'Python 位元組碼／工具快取', GREEN, 'Python 會自動重新產生，可放心刪。'
        if 'dependency' in info:
            return kind, f'{info["dependency"]}的一部分', RED, (
                '單獨刪一個檔案會讓專案壞掉。不用這個專案時，到「開發專案產物」整個資料夾一起清。')
        if 'game' in info:
            return kind, info['game'], RED, '遊戲本體檔案。不玩了請從遊戲平台解除安裝，單獨刪檔會讓遊戲壞掉。'
        if 'red' in info:
            return kind, info['red'], RED, '系統或已安裝程式的一部分。請用 Windows「應用程式」解除安裝或磁碟清理，不要直接刪。'
        if ext in ('.dmp', '.mdmp', '.hdmp'):
            return '日誌與傾印', '當機傾印', GREEN, '程式當機時留下的記憶體傾印。除非正在除錯，否則可以刪。'
        if ext in BUILD_EXT or 'build' in info and ext in ('.dll', '.exe', '.lib', '.a', '.so', '.jar', '.class', '.map'):
            return '程式與專案', '編譯輸出', GREEN, '重新建置就會產生。整個專案的建置資料夾可在「開發專案產物」一起清。'
        if (ext in ('.tmp', '.temp') or lower.startswith('~$')) and age > 7:
            return '暫存與快取', '殘留暫存檔', GREEN, '超過 7 天的暫存檔，通常是程式沒清乾淨留下的。'
        if ext in ('.log', '.etl') and size >= 50 * 1024 ** 2:
            return '日誌與傾印', '記錄檔', GREEN, '程式的記錄檔，除非正在查問題，否則可以刪。'
        if info.get('appdata'):
            return kind, '應用程式資料', RED, '程式的設定或資料。請從該程式內清除，或解除安裝程式。'
        if info.get('personal') == '下載資料夾' and kind in ('安裝程式與映像', '壓縮檔'):
            if age > 30:
                return kind, f'下載的{"安裝檔" if kind == "安裝程式與映像" else "壓縮檔"}', GREEN, (
                    f'{int(age)} 天前下載的。已經安裝或解壓過就可以刪，需要時再下載。')
            return kind, f'最近下載的{"安裝檔" if kind == "安裝程式與映像" else "壓縮檔"}', AMBER, '最近才下載，確認已安裝或解壓後再刪。'
        if ext in MODEL_EXT and size >= 100 * 1024 ** 2:
            return '模型與資源', 'AI 模型檔', AMBER, '大型模型權重。確認沒有程式在用再刪。'
        if ext in ('.iso', '.img') or kind == '安裝程式與映像' and ext != '.exe':
            return kind, '安裝映像或安裝檔', AMBER, '系統或軟體的安裝來源。已經裝好通常可以刪，需要時再下載。'
        if kind == '備份與郵件':
            return kind, '備份檔', AMBER, '舊的備份。確認還有其他備份或不需要還原後再刪。'
        cloud = '（雲端同步，刪了雲端也會一起刪）' if info['cloud'] else ''
        if kind in MEDIA:
            return kind, f'個人{kind}{cloud}', AMBER, '你自己的檔案，只有你能決定。不常用可以移到外接硬碟或雲端。'
        if kind == '壓縮檔':
            return kind, f'壓縮檔{cloud}', AMBER, '確認已經解壓或不再需要後再刪。'
        if kind == '資料庫與資料集':
            return kind, f'資料庫或資料集{cloud}', AMBER, '可能是程式或專案正在使用的資料，先確認來源。'
        location = info.get('personal')
        return kind, f'{location or "其他檔案"}{cloud}', AMBER, '無法自動判斷用途，請在總管中查看。'


def describe(what, verdict):
    return f'{"🟢" if verdict == GREEN else "🟠" if verdict == AMBER else "🔴"} {what}'
