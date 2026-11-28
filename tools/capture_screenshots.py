"""Generate anonymized, populated screenshots of Disk Inspector for all 8 locales.

Captures 5 pages per locale (dashboard, quick-clean, projects, ai-models, games) with made-up demo data,
using an isolated temporary LOCALAPPDATA so real user data and paths never appear.

Usage (from the repo root):
    py -3.12 tools/capture_screenshots.py [--out <folder>] [--locales zh-tw,en]

Writes <page>-<locale>.png to --out (default: ../luck/src/software/disk-inspector, the website's
screenshot folder) and refreshes the README images in docs/images (zh-tw and en).
The update check is switched off, so nothing is sent to tarokit.com.
"""

import argparse
import ctypes as ct
import json
import os
import shutil
import sys
import tempfile
import time
from ctypes import wintypes as wt
from pathlib import Path

from PIL import Image

REPO = Path(__file__).resolve().parents[1]
OUT_DIR = REPO.parent / 'luck' / 'src' / 'software' / 'disk-inspector'
DOCS_DIR = REPO / 'docs' / 'images'
sys.path.insert(0, str(REPO))

# Isolate LOCALAPPDATA before importing app/i18n/devpages.
TMP_ROOT = Path(tempfile.mkdtemp(prefix='disk_inspector_shots_'))
os.environ['LOCALAPPDATA'] = str(TMP_ROOT)

import aimodels
import cleaners
import dashboard
import devpages
import games
import i18n
import projects
import updates
import app as disk_app
from i18n import t

updates.due = lambda now=None: False  # never contact tarokit.com while taking screenshots


def refuse_real_scan(*args, **kwargs):
    # A demo cache the app does not accept would make a page search this PC and put real paths in a screenshot.
    raise RuntimeError('screenshot run tried to read this PC; update the demo data to the current cache format')


aimodels.find = games.find = projects.find = cleaners.measure = refuse_real_scan

GB = 1024 ** 3
MB = 1024 ** 2
NOW = time.mktime((2026, 11, 27, 14, 30, 0, 0, 0, -1))
DAY = 86400


def make_quick_cache():
    """Realistic anonymized Quick Clean cache covering every target in cleaners.CATALOG."""
    populated = {
        'user_temp': (1.42 * GB, 4120, [r'C:\Users\dev\AppData\Local\Temp']),
        'windows_temp': (380 * MB, 610, [r'C:\Windows\Temp']),
        'wu_download': (2.15 * GB, 420, [r'C:\Windows\SoftwareDistribution\Download']),
        'delivery_opt': (1.68 * GB, 88, [r'C:\Windows\ServiceProfiles\NetworkService\AppData\Local\Microsoft\Windows\DeliveryOptimization\Cache']),
        'user_dumps': (640 * MB, 6, [r'C:\Users\dev\AppData\Local\CrashDumps']),
        'thumbcache': (290 * MB, 34, [r'C:\Users\dev\AppData\Local\Microsoft\Windows\Explorer']),
        'shader_cache': (1.26 * GB, 512, [r'C:\Users\dev\AppData\Local\NVIDIA\DXCache']),
        'recyclebin': (6.84 * GB, 195, [r'C:\$Recycle.Bin']),
        'hiberfil': (12.8 * GB, 1, [r'C:\hiberfil.sys']),
        'chrome': (1.85 * GB, 3840, [r'C:\Users\dev\AppData\Local\Google\Chrome\User Data\Default\Cache']),
        'edge': (620 * MB, 1420, [r'C:\Users\dev\AppData\Local\Microsoft\Edge\User Data\Default\Cache']),
        'npm': (2.94 * GB, 18400, [r'C:\Users\dev\AppData\Local\npm-cache']),
        'pnpm': (4.35 * GB, 29100, [r'C:\Users\dev\AppData\Local\pnpm\store\v3']),
        'pip': (3.12 * GB, 890, [r'C:\Users\dev\AppData\Local\pip\Cache']),
        'uv': (4.86 * GB, 11200, [r'C:\Users\dev\AppData\Local\uv\cache']),
        'nuget_packages': (3.45 * GB, 14600, [r'C:\Users\dev\.nuget\packages']),
        'gradle': (5.20 * GB, 9800, [r'C:\Users\dev\.gradle\caches']),
        'cargo': (2.38 * GB, 7400, [r'C:\Users\dev\.cargo\registry\cache']),
        'go_build': (1.54 * GB, 4200, [r'C:\Users\dev\AppData\Local\go-build']),
        'playwright': (1.92 * GB, 680, [r'C:\Users\dev\AppData\Local\ms-playwright']),
        'vscode': (940 * MB, 2150, [r'C:\Users\dev\AppData\Roaming\Code\Cache']),
        'cursor': (1.18 * GB, 2640, [r'C:\Users\dev\AppData\Roaming\Cursor\Cache']),
        'vscode_workspaces': (780 * MB, 910, [r'C:\Users\dev\AppData\Roaming\Code\User\workspaceStorage']),
        'hf_hub': (38.6 * GB, 142, [r'C:\Users\dev\.cache\huggingface\hub']),
        'hf_xet': (3.75 * GB, 64, [r'C:\Users\dev\.cache\huggingface\xet']),
        'torch': (4.10 * GB, 18, [r'C:\Users\dev\.cache\torch\hub']),
        'ml_compile': (1.35 * GB, 920, [r'C:\Users\dev\.triton\cache']),
        'ollama': (24.4 * GB, 36, [r'C:\Users\dev\.ollama\models']),
        'lmstudio': (16.2 * GB, 12, [r'C:\Users\dev\.lmstudio\models']),
        'docker': (31.5 * GB, 1, [r'C:\Users\dev\AppData\Local\Docker\wsl\disk\docker_data.vhdx']),
        'wsl': (18.9 * GB, 1, [r'C:\Users\dev\AppData\Local\Packages\CanonicalGroupLimited.Ubuntu\LocalState\ext4.vhdx']),
    }
    measures = {}
    checked = []
    for target in cleaners.CATALOG:
        if target.key in populated:
            size, files, roots = populated[target.key]
            size = int(size)
            tool = target.command[0] if target.command else None
            measures[target.key] = {
                'size': size,
                'files': files,
                'eligible': size,
                'roots': roots,
                'running': [],
                'tool': tool,
            }
            if target.safety == cleaners.SAFE and not target.admin:
                checked.append(target.key)
        else:
            measures[target.key] = {
                'size': 0, 'files': 0, 'eligible': 0, 'roots': [], 'running': [], 'tool': None
            }
    return {'measures': measures, 'checked': checked, 'touched': []}


def make_projects_cache():
    """Realistic anonymized ProjectArtifacts cache translated into the active locale."""
    rows = [
        (r'D:\code\nextjs-storefront\node_modules', 'nextjs-storefront', 'Node.js', t('projects.label.node_modules'), int(1.64 * GB), 48200, 92, 'npm install / pnpm install', True),
        (r'D:\code\comfy-video-tools\.venv', 'comfy-video-tools', 'Python', t('projects.label.venv'), int(4.82 * GB), 31500, 74, 'uv sync / pip install -r requirements.txt', True),
        (r'D:\code\rust-media-indexer\target', 'rust-media-indexer', 'Rust', t('projects.label.cargo'), int(3.95 * GB), 6420, 61, 'cargo build', False),
        (r'D:\code\analytics-dashboard\node_modules', 'analytics-dashboard', 'Node.js', t('projects.label.node_modules'), int(1.18 * GB), 36100, 48, 'npm install / pnpm install', True),
        (r'D:\code\rag-eval-bench\.venv', 'rag-eval-bench', 'Python', t('projects.label.venv'), int(2.74 * GB), 19400, 43, 'uv sync / pip install -r requirements.txt', True),
        (r'D:\code\flutter-companion\build', 'flutter-companion', 'Flutter', t('projects.label.flutter_build'), int(1.42 * GB), 4900, 55, 'flutter build', False),
        (r'D:\code\nextjs-storefront\.next', 'nextjs-storefront', 'Node.js', t('projects.label.next'), int(680 * MB), 2180, 92, 'npm run build / dev', False),
        (r'D:\code\desktop-sync\bin', 'desktop-sync', '.NET', t('projects.label.named_build', name='bin'), int(510 * MB), 890, 38, 'dotnet build', False),
        (r'D:\code\tarokit-web\node_modules', 'tarokit-web', 'Node.js', t('projects.label.node_modules'), int(890 * MB), 24100, 3, 'npm install / pnpm install', True),
        (r'D:\code\agent-sandbox\.venv', 'agent-sandbox', 'Python', t('projects.label.venv'), int(1.96 * GB), 14800, 1, 'uv sync / pip install -r requirements.txt', True),
        (r'D:\code\image-upscaler\__pycache__', 'image-upscaler', 'Python', t('projects.label.pycache'), int(145 * MB), 420, 118, t('projects.rebuild.auto'), False),
    ]
    items = []
    checked = []
    for path, proj, stack, label, size, files, idle, rebuild, heavy in rows:
        items.append({
            'path': path, 'project': proj, 'stack': stack, 'label': label,
            'size': size, 'files': files, 'idle_days': idle, 'rebuild': rebuild, 'heavy': heavy,
        })
        if idle >= 30:
            checked.append(path)
    return {'items': items, 'checked': checked}


def make_aimodels_cache():
    """Realistic anonymized AiModels cache translated into the active locale."""
    cat_model = t('ai.cat_model')
    cat_pre = t('ai.cat_pretrained')
    cat_ds = t('ai.cat_dataset')
    rows = [
        aimodels.Model('Hugging Face', 'black-forest-labs/FLUX.1-dev', cat_model, int(23.8 * GB), NOW - 12 * DAY,
                       r'C:\Users\dev\.cache\huggingface\hub\models--black-forest-labs--FLUX.1-dev', 'recycle', t('ai.note_hf')),
        aimodels.Model('ComfyUI / SD', 'flux1-dev-fp8.safetensors', t('verdict.comfy.diffusion_models'), int(11.9 * GB), NOW - 45 * DAY,
                       r'D:\AI\ComfyUI\models\diffusion_models\flux1-dev-fp8.safetensors', 'recycle',
                       t('ai.note_comfy', root=r'D:\AI\ComfyUI\models'), digest='demo:flux', file_id=[1, 1]),
        aimodels.Model('ComfyUI / SD', 'flux1-dev-fp8.safetensors', t('verdict.comfy.diffusion_models'), int(11.9 * GB), NOW - 18 * DAY,
                       r'D:\AI\StabilityMatrix\Models\DiffusionModels\flux1-dev-fp8.safetensors', 'recycle',
                       t('ai.note_comfy', root=r'D:\AI\StabilityMatrix\Models'),
                       digest='demo:flux', file_id=[1, 2]),
        aimodels.Model('Ollama', 'qwen2.5-coder:32b', cat_model, int(19.8 * GB), NOW - 4 * DAY,
                       r'C:\Users\dev\.ollama\models\manifests\registry.ollama.ai\library\qwen2.5-coder\32b', 'ollama',
                       t('ai.note_ollama', tag='qwen2.5-coder:32b', root=r'C:\Users\dev\.ollama\models'),
                       extra={'tag': 'qwen2.5-coder:32b'}),
        aimodels.Model('LM Studio', 'Meta-Llama-3.1-8B-Instruct-Q6_K.gguf', cat_model, int(6.6 * GB), NOW - 26 * DAY,
                       r'C:\Users\dev\.lmstudio\models\lmstudio-community\Meta-Llama-3.1-8B-Instruct-GGUF\Meta-Llama-3.1-8B-Instruct-Q6_K.gguf',
                       'recycle', t('ai.note_lmstudio')),
        aimodels.Model('ComfyUI / SD', 'sd_xl_base_1.0.safetensors', t('verdict.comfy.checkpoints'), int(6.94 * GB), NOW - 91 * DAY,
                       r'D:\AI\ComfyUI\models\checkpoints\sd_xl_base_1.0.safetensors', 'recycle',
                       t('ai.note_comfy', root=r'D:\AI\ComfyUI\models'), digest='demo:sdxl', file_id=[1, 3]),
        aimodels.Model('ComfyUI / SD', 'sd_xl_base_1.0.safetensors', t('verdict.comfy.checkpoints'), int(6.94 * GB), NOW - 62 * DAY,
                       r'D:\AI\ComfyUI_backup\models\checkpoints\sd_xl_base_1.0.safetensors', 'recycle',
                       t('ai.note_comfy', root=r'D:\AI\ComfyUI_backup\models'),
                       digest='demo:sdxl', file_id=[1, 4]),
        aimodels.Model('Ollama', 'llama3.2:latest', cat_model, int(2.02 * GB), NOW - 8 * DAY,
                       r'C:\Users\dev\.ollama\models\manifests\registry.ollama.ai\library\llama3.2\latest', 'ollama',
                       t('ai.note_ollama', tag='llama3.2:latest', root=r'C:\Users\dev\.ollama\models'),
                       extra={'tag': 'llama3.2:latest'}),
        aimodels.Model('Hugging Face', 'openai/whisper-large-v3', cat_model, int(3.09 * GB), NOW - 33 * DAY,
                       r'C:\Users\dev\.cache\huggingface\hub\models--openai--whisper-large-v3', 'recycle', t('ai.note_hf')),
        aimodels.Model('Hugging Face', 'BAAI/bge-m3', cat_model, int(2.27 * GB), NOW - 21 * DAY,
                       r'C:\Users\dev\.cache\huggingface\hub\models--BAAI--bge-m3', 'recycle', t('ai.note_hf')),
        aimodels.Model('PyTorch Hub', 'sam_vit_h_4b8939.pth', cat_pre, int(2.56 * GB), NOW - 54 * DAY,
                       r'C:\Users\dev\.cache\torch\hub\checkpoints\sam_vit_h_4b8939.pth', 'recycle', t('ai.note_torch')),
        aimodels.Model('Hugging Face', 'wikimedia/wikipedia', cat_ds, int(4.45 * GB), NOW - 40 * DAY,
                       r'C:\Users\dev\.cache\huggingface\hub\datasets--wikimedia--wikipedia', 'recycle', t('ai.note_hf')),
    ]
    return {'version': 2, 'models': [m.to_json() for m in rows]}


def make_games_cache():
    """Realistic anonymized GameLibrary cache across major PC launchers."""
    rows = [
        games.Game('steam', 'Baldur\'s Gate 3', 'D:\\', int(146.4 * GB), NOW - 6 * DAY,
                   r'D:\SteamLibrary\steamapps\common\Baldurs Gate 3', appid='1086940'),
        games.Game('steam', 'Black Myth: Wukong', 'D:\\', int(128.6 * GB), NOW - 19 * DAY,
                   r'D:\SteamLibrary\steamapps\common\BlackMythWukong', appid='2358720'),
        games.Game('hoyoplay', 'Genshin Impact', 'C:\\', int(104.2 * GB), NOW - 2 * DAY,
                   r'C:\Program Files\HoYoPlay\games\Genshin Impact game'),
        games.Game('steam', 'Cyberpunk 2077', 'D:\\', int(89.5 * GB), NOW - 41 * DAY,
                   r'D:\SteamLibrary\steamapps\common\Cyberpunk 2077', appid='1091500'),
        games.Game('epic', 'Alan Wake 2', 'D:\\', int(84.1 * GB), NOW - 58 * DAY,
                   r'D:\Epic Games\AlanWake2'),
        games.Game('hoyoplay', 'Honkai: Star Rail', 'C:\\', int(68.7 * GB), NOW - 5 * DAY,
                   r'C:\Program Files\HoYoPlay\games\Star Rail Games'),
        games.Game('steam', 'Elden Ring', 'D:\\', int(66.3 * GB), NOW - 74 * DAY,
                   r'D:\SteamLibrary\steamapps\common\ELDEN RING', appid='1245620'),
        games.Game('xbox', 'Forza Horizon 5', 'D:\\', int(138.9 * GB), NOW - 31 * DAY,
                   r'D:\XboxGames\Forza Horizon 5'),
        games.Game('riot', 'VALORANT', 'C:\\', int(48.2 * GB), NOW - 3 * DAY,
                   r'C:\Riot Games\VALORANT'),
        games.Game('battlenet', 'Diablo IV', 'D:\\', int(94.8 * GB), NOW - 27 * DAY,
                   r'D:\Games\Diablo IV'),
        games.Game('steam', 'Wuthering Waves', 'D:\\', int(57.6 * GB), NOW - 9 * DAY,
                   r'D:\SteamLibrary\steamapps\common\Wuthering Waves', appid='3513350'),
        games.Game('epic', 'Fortnite', 'C:\\', int(36.2 * GB), NOW - 1 * DAY,
                   r'C:\Program Files\Epic Games\Fortnite'),
        games.Game('steam', 'Hollow Knight: Silksong', 'D:\\', int(7.6 * GB), NOW - 15 * DAY,
                   r'D:\SteamLibrary\steamapps\common\Hollow Knight Silksong'),
    ]
    return [g.to_json() for g in rows]


def make_cleanup_cache():
    return {'kind': 'quick', 'space_delta': {}, 'items': [
        {'target': key, 'status': 'completed', 'bytes': int(size * GB), 'errors': []}
        for key, size in (('npm', 2.9), ('pip', 3.1), ('user_temp', 1.4))]}


def demo_dashboard():
    """Drive sizes and the space trend come from this PC otherwise, so both are replaced with demo values."""
    dashboard.Dashboard.drives = lambda self: [
        {'root': root, 'total': total * GB, 'free': free * GB, 'ratio': (total - free) / total}
        for root, total, free in (('C:\\', 953, 86), ('D:\\', 1863, 612))]

    def load_trend(self):
        self.trend_key = ('first', 'second', 'third')
        stamps = [int((NOW - days * DAY) * 1e9) for days in (30, 14, 0)]
        self.trend_result = {
            'points': list(zip(stamps, (int(1795 * GB), int(1938 * GB), int(2118 * GB)))),
            'since': stamps[1],
            'growth': [(r'D:\SteamLibrary\steamapps\common', int(128.6 * GB)),
                       (r'C:\Users\dev\.cache\huggingface', int(26.1 * GB)),
                       (r'D:\code\comfy-video-tools\.venv', int(4.8 * GB))],
        }

    dashboard.Dashboard.load_trend = load_trend


class BITMAPINFOHEADER(ct.Structure):
    _fields_ = [
        ('biSize', wt.DWORD), ('biWidth', wt.LONG), ('biHeight', wt.LONG),
        ('biPlanes', wt.WORD), ('biBitCount', wt.WORD), ('biCompression', wt.DWORD),
        ('biSizeImage', wt.DWORD), ('biXPelsPerMeter', wt.LONG), ('biYPelsPerMeter', wt.LONG),
        ('biClrUsed', wt.DWORD), ('biClrImportant', wt.DWORD),
    ]


class BITMAPINFO(ct.Structure):
    _fields_ = [('bmiHeader', BITMAPINFOHEADER), ('bmiColors', wt.DWORD * 3)]


def capture_window(root, out_path: Path):
    """Capture the full top-level Tk window using Win32 PrintWindow (PW_RENDERFULLCONTENT)."""
    user32 = ct.windll.user32
    gdi32 = ct.windll.gdi32
    hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
    rect = wt.RECT()
    user32.GetWindowRect(hwnd, ct.byref(rect))
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    hwnd_dc = user32.GetWindowDC(hwnd)
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bmp)
    PW_RENDERFULLCONTENT = 2
    user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ct.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = width
    bmi.bmiHeader.biHeight = -height
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    buf = ct.create_string_buffer(width * height * 4)
    gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ct.byref(bmi), 0)
    gdi32.SelectObject(mem_dc, old)
    gdi32.DeleteObject(bmp)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(hwnd, hwnd_dc)
    img = Image.frombuffer('RGB', (width, height), buf, 'raw', 'BGRX', 0, 1)
    # Trim Windows 10/11 invisible drop-shadow border (7px left/right/bottom on DWM windows).
    dwm = ct.windll.dwmapi
    ext = wt.RECT()
    DWMWA_EXTENDED_FRAME_BOUNDS = 9
    if dwm.DwmGetWindowAttribute(hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ct.byref(ext), ct.sizeof(ext)) == 0:
        left = max(0, ext.left - rect.left)
        top = max(0, ext.top - rect.top)
        right = min(width, ext.right - rect.left)
        bottom = min(height, ext.bottom - rect.top)
        if right - left > 100 and bottom - top > 100:
            img = img.crop((left, top, right, bottom))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format='PNG', optimize=True)
    return img.size


def pump(root, seconds=0.35):
    end = time.time() + seconds
    while time.time() < end:
        root.update()
        time.sleep(0.02)


def write_caches_for_locale(locale_code: str):
    i18n.init(locale_code)
    devpages.DATA = TMP_ROOT / 'TaroKit' / 'DiskInspector'
    devpages.SETTINGS = devpages.DATA / 'settings.json'
    devpages.DATA.mkdir(parents=True, exist_ok=True)
    devpages.SETTINGS.write_text(json.dumps({'language': locale_code, 'stale_days': 30}, ensure_ascii=False), encoding='utf-8')
    for name, payload in (('quick', make_quick_cache()), ('projects', make_projects_cache()), ('aimodels', make_aimodels_cache()), ('games', make_games_cache()), ('last-cleanup', make_cleanup_cache())):
        (devpages.DATA / f'{name}.json').write_text(json.dumps({'time': NOW, 'data': payload}, ensure_ascii=False), encoding='utf-8')


def capture_locale(locale_code: str):
    write_caches_for_locale(locale_code)
    import tkinter as tk
    root = tk.Tk()
    # Match crisp 1360x920 logical size -> ~1700x1150 at 125% scaling.
    root.geometry('1540x940+20+10')
    app = disk_app.App(root, devpages.DATA)
    root.geometry('1540x940+20+10')
    pump(root, 0.5)

    results = {}
    # Dashboard (the start page)
    app.show('dashboard')
    pump(root, 0.8)
    results['dashboard'] = capture_window(root, OUT_DIR / f'dashboard-{locale_code}.png')

    # 1. Quick Clean page
    app.show('quick')
    quick_page = app.pages['quick']
    # Select a representative green item so bottom detail text is populated.
    for iid, target in quick_page.items.items():
        if target.key == 'uv':
            quick_page.tree.selection_set(iid)
            quick_page.tree.focus(iid)
            quick_page.describe()
            break
    pump(root, 0.35)
    results['quick'] = capture_window(root, OUT_DIR / f'quick-clean-{locale_code}.png')

    # 2. Dev Project Artifacts page
    app.show('projects')
    proj_page = app.pages['projects']
    proj_page.roots = [r'D:\code', r'C:\Users\dev\source\repos']
    proj_page.show_roots()
    first_proj = proj_page.tree.get_children()
    if first_proj:
        proj_page.tree.selection_set(first_proj[0])
        proj_page.tree.focus(first_proj[0])
    pump(root, 0.35)
    results['projects'] = capture_window(root, OUT_DIR / f'projects-{locale_code}.png')

    # 3. AI Models page
    app.show('ai')
    ai_page = app.pages['ai']
    # Check duplicate models and select one duplicate so bottom detail highlights the duplicate!
    for iid, model in ai_page.found.items():
        if model.duplicate_of:
            ai_page.checked.add(iid)
            ai_page.render(iid)
            ai_page.tree.selection_set(iid)
            ai_page.tree.focus(iid)
    ai_page.update_summary()
    ai_page.describe()
    pump(root, 0.35)
    results['ai'] = capture_window(root, OUT_DIR / f'ai-models-{locale_code}.png')

    # 4. Games Library page
    app.show('games')
    games_page = app.pages['games']
    first_game = games_page.tree.get_children()
    if first_game:
        games_page.tree.selection_set(first_game[0])
        games_page.tree.focus(first_game[0])
        games_page.describe()
    pump(root, 0.35)
    results['games'] = capture_window(root, OUT_DIR / f'games-{locale_code}.png')

    app.close()
    try:
        root.destroy()
    except Exception:
        pass
    return results


# README images: (website file, docs/images file)
DOCS_COPIES = (
    ('dashboard-zh-tw.png', 'dashboard-zh-tw.png'),
    ('dashboard-en.png', 'dashboard-en.png'),
    ('quick-clean-zh-tw.png', 'quick-clean.png'),
    ('quick-clean-en.png', 'quick-clean-en.png'),
    ('projects-zh-tw.png', 'projects-zh-tw.png'),
    ('projects-en.png', 'projects-en.png'),
    ('ai-models-zh-tw.png', 'ai-models-zh-tw.png'),
    ('ai-models-en.png', 'ai-models-en.png'),
    ('games-zh-tw.png', 'games-zh-tw.png'),
    ('games-en.png', 'games-en.png'),
)


def main():
    global OUT_DIR
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--out', type=Path, default=OUT_DIR, help='folder for <page>-<locale>.png')
    parser.add_argument('--locales', default='', help='comma-separated locale codes (default: all 8)')
    args = parser.parse_args()
    OUT_DIR = args.out
    try:
        ct.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    demo_dashboard()
    locales = [code for code, _ in i18n.SUPPORTED_LOCALES]
    if args.locales:
        wanted = [code.strip() for code in args.locales.split(',') if code.strip()]
        unknown = [code for code in wanted if code not in locales]
        if unknown:
            parser.error(f'unknown locale(s): {", ".join(unknown)}')
        locales = wanted
    for code in locales:
        res = capture_locale(code)
        print(f'{code}: {res}', flush=True)
    for source, target in DOCS_COPIES:
        if (OUT_DIR / source).is_file():
            shutil.copyfile(OUT_DIR / source, DOCS_DIR / target)
    shutil.rmtree(TMP_ROOT, ignore_errors=True)


if __name__ == '__main__':
    main()
