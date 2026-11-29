"""Say what a file is and whether it can be deleted.

Every file gets one of three verdicts:
  GREEN  deletable — rebuildable cache, dump, build output or old download
  AMBER  review    — the user's own data, models or archives: their call
  RED    keep      — system, installed programs, VM disks or a dependency that breaks if one file goes
Folder-level facts are cached so a multi-million-file scan stays fast.
"""

import os
import time
from functools import lru_cache
from pathlib import Path

import cleaners
import windows
from i18n import t

GREEN, AMBER, RED = 'green', 'amber', 'red'
RULES_VERSION = 1
LEGACY_VERDICTS = {'可刪除': GREEN, '看情況': AMBER, '不能刪': RED}
LEVEL = {GREEN: 'green', AMBER: 'amber', RED: 'red'}
DAY = 86400
DAY_NS = DAY * 1_000_000_000
GIB = 1024 ** 3


def normalize(value):
    return LEGACY_VERDICTS.get(value, value)


def label(value):
    code = normalize(value)
    if code in (GREEN, AMBER, RED):
        return t(f'verdict.{code}')
    return value


def db_values(code):
    """Return both canonical and legacy SQLite values for a verdict code."""
    legacy = {GREEN: '可刪除', AMBER: '看情況', RED: '不能刪'}.get(code)
    return (code, legacy) if legacy else (code,)


FILE_TYPES = {
    'game': 'ucas utoc ushaderprecache uasset umap upk ba2 bsa esm esp esl vpk rpf ggpk usm bk2 bik cpk wem bnk',
    'video': 'mp4 mkv mov avi wmv m4v webm mts m2ts ts mpg mpeg flv',
    'photo': 'jpg jpeg png gif webp heic heif tiff raw dng cr2 nef arw psd psb ai svg',
    'audio': 'mp3 wav flac aac m4a ogg opus aiff',
    'archive': 'zip rar 7z tar gz bz2 xz zst tgz',
    'installer': 'iso img msi msix msixbundle appx exe cab',
    'vm': 'vhd vhdx vmdk vdi qcow qcow2 ova ovf avhdx',
    'backup': 'bak backup tib wim esd pst ost bkf',
    'db': 'db sqlite sqlite3 mdb accdb ldf mdf sql parquet h5 feather csv arrow npy npz',
    'doc': 'pdf doc docx ppt pptx xls xlsx txt md rtf odt epub',
    'code': 'py js ts tsx c cpp cs rs go json ipynb sln blend prproj aep drp',
    'model': 'gguf safetensors sft pt onnx ckpt pth pak bundle asset unitypackage',
    'log': 'log dmp mdmp etl hdmp',
}
TYPE_CODES = ('game', 'video', 'photo', 'audio', 'archive', 'installer', 'vm', 'backup',
              'db', 'doc', 'code', 'model', 'log', 'cache', 'system', 'other')
TYPE_CODE_SET = frozenset(TYPE_CODES)
GAME_EXT = frozenset(f'.{ext}' for ext in FILE_TYPES['game'].split())
EXTENSIONS = {f'.{ext}': kind for kind, extensions in FILE_TYPES.items() for ext in extensions.split()}
MEDIA = {'video', 'photo', 'audio', 'doc'}
MODEL_EXT = {'.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.gguf', '.onnx', '.bin', '.ggml'}
BUILD_EXT = {'.obj', '.o', '.pdb', '.ilk', '.pch', '.ipch', '.tlog', '.idb', '.iobj', '.ipdb', '.exp', '.lastbuildstate'}

COMFY_CATEGORIES = {
    'checkpoints': 'verdict.comfy.checkpoints', 'loras': 'LoRA', 'lora': 'LoRA', 'vae': 'VAE',
    'clip': 'verdict.comfy.clip', 'text_encoders': 'verdict.comfy.text_encoders', 'unet': 'UNet',
    'diffusion_models': 'verdict.comfy.diffusion_models', 'controlnet': 'ControlNet',
    'upscale_models': 'verdict.comfy.upscale_models', 'embeddings': 'Embedding', 'clip_vision': 'CLIP Vision',
    'ipadapter': 'IP-Adapter', 'style_models': 'verdict.comfy.style_models', 'hypernetworks': 'Hypernetwork',
    'animatediff_models': 'AnimateDiff', 'insightface': 'InsightFace',
    'facerestore_models': 'verdict.comfy.facerestore_models', 'sams': 'verdict.comfy.sams',
    'ultralytics': 'verdict.comfy.ultralytics', 'llm': 'LLM', 'stablediffusion': 'Stable Diffusion',
    'lycoris': 'LyCORIS', 'gligen': 'GLIGEN', 'photomaker': 'PhotoMaker',
    'model_patches': 'verdict.comfy.model_patches', 'latent_upscale_models': 'verdict.comfy.latent_upscale_models',
}


def comfy_category_label(folder):
    val = COMFY_CATEGORIES.get(folder)
    if not val:
        return None
    return t(val) if val.startswith('verdict.') else val


def type_label(code):
    return t(f'verdict.type.{code}') if code in TYPE_CODE_SET else code


SYSTEM_FILES = {
    'pagefile.sys': ('verdict.sys.pagefile_what', 'verdict.sys.pagefile_reason'),
    'swapfile.sys': ('verdict.sys.swapfile_what', 'verdict.sys.swapfile_reason'),
    'hiberfil.sys': ('verdict.sys.hiberfil_what', 'verdict.sys.hiberfil_reason'),
    'memory.dmp': ('verdict.sys.memory_dmp_what', None),
}
GAMES = (
    ('steamapps', 'Steam'), ('epic games', 'Epic'), ('xboxgames', 'Xbox'),
    ('riot games', 'Riot'), ('gog galaxy', 'GOG'), ('ea games', 'EA'),
    ('origin games', 'EA Origin'), ('ubisoft game launcher', 'Ubisoft'),
    ('battle.net', 'Battle.net'), ('hoyoplay', 'HoYoPlay'),
    ('mihoyo launcher', 'miHoYo'), ('rockstar games', 'Rockstar'),
    ('kuro games', 'Kuro Games'), ('kurogame', 'Kuro Games'),
    ('gryphlink', 'Gryphline'), ('gryphline', 'Gryphline'),
    ('hypergryph', 'Hypergryph'), ('wegameapps', 'WeGame'),
    ('wargaming.net', 'Wargaming'), ('garena', 'Garena'),
    ('ncsoft', 'NCSOFT'), ('nexon', 'Nexon'), ('pearlabyss', 'Pearl Abyss'),
)
GAME_PLATFORMS = dict(GAMES)
GAME_SUBFOLDERS = {
    'steamapps': ('common',),
    'hoyoplay': ('games',),
    'mihoyo launcher': ('games',),
    'gog galaxy': ('games',),
    'ubisoft game launcher': ('games',),
    'kuro games': ('games',),
    'gryphlink': ('games',),
    'gryphline': ('games',),
    'hypergryph': ('games',),
    'wegameapps': ('rail_apps',),
}
STANDALONE_GAMES = frozenset((
    # miHoYo / HoYoverse (standalone installs without HoYoPlay / miHoYo Launcher)
    'genshin impact', 'genshin impact game', 'genshinimpact', 'genshinimpact_data',
    'yuanshen', 'yuanshen_data', '原神',
    'star rail', 'star rail games', 'honkai star rail', 'honkai_star_rail',
    'starrail', 'starrail_data', '崩壞：星穹鐵道', '崩坏：星穹鐵道', '崩壞星穹鐵道', '崩坏星穹鐵道',
    'zenlesszonezero', 'zenless zone zero', 'zenlesszonezero game', 'zenlesszonezero_data',
    '絕區零', '绝区零',
    'honkai impact 3', 'honkai impact 3rd', 'bh3', 'bh3_data', '崩壞3', '崩坏3',
    # Neverness To Everness (異環)
    'neverness to everness', 'nevernesstoeverness', '異環', '异环',
    # Wuthering Waves (鳴潮)
    'wuthering waves', 'wuthering waves game', 'wutheringwaves', '鳴潮', '鸣潮',
    # Other major standalone PC games
    'arknights endfield', 'arknights-endfield', 'endfield game', 'endfield_data',
    '明日方舟：終末地', '明日方舟终末地',
    'tower of fantasy', 'toweroffantasy', '幻塔',
    'punishing gray raven', '戰雙帕彌什', '战双帕弥什',
    'infinity nikki', 'infinitynikki', '無限暖暖', '无限暖暖',
    'goddess of victory nikke', 'nikke',
    'snowbreak', 'snowbreak containment zone', '塵白禁區', '尘白禁区',
    'where winds meet', '燕雲十六聲', '燕云十六声',
    'black desert', 'black desert online', '黑色沙漠',
    'final fantasy xiv', 'final fantasy xiv - a realm reborn',
    'league of legends', 'valorant',
    'world of warcraft', 'diablo iv', 'overwatch',
    'path of exile', 'path of exile 2', 'warframe',
    'escape from tarkov', 'star citizen', 'robertsspaceindustries',
    'maplestory', 'maple story', 'osu!',
))
_NON_GAME_DATA_PREFIXES = (
    'user_', 'app_', 'test_', 'train_', 'model_', 'raw_', 'temp_', 'cache_', 'log_', 'db_', 'web_',
)
_GAME_WRAPPERS = frozenset(('client', 'game', 'windows', 'windowsnoeditor', 'win64', 'binaries'))
_GAME_GENERIC_ROOTS = frozenset((
    'program files', 'program files (x86)', 'programdata', 'games',
    'users', 'appdata', 'local', 'roaming', 'locallow',
))
GAME_PATH_HINTS = (
    tuple(marker for marker, _ in GAMES)
    + tuple(STANDALONE_GAMES)
    + (
        'windowsnoeditor', f'{os.sep}paks', f'{os.sep}patchpaks', f'{os.sep}tagpatchpaks',
        'streamingassets', 'il2cpp_data', f'_data{os.sep}persistent', f'_data{os.sep}assetbundles',
    )
)
DEPENDENCIES = {'node_modules': 'verdict.dep.node_modules', 'site-packages': 'verdict.dep.site_packages',
                '.git': 'verdict.dep.git', '.venv': 'verdict.dep.venv', 'venv': 'verdict.dep.venv',
                'vendor': 'verdict.dep.vendor'}
CLOUD = ('onedrive', 'dropbox', 'icloud', 'google drive', 'googledrive', 'box')


def _standalone_game_title(parts, original, anchor, fallback=''):
    """Extract a readable game folder name preceding a packaged Unreal/Unity marker."""
    idx = anchor - 1
    while idx > 0 and parts[idx] in _GAME_WRAPPERS:
        idx -= 1
    if idx >= 0 and parts[idx] not in _GAME_GENERIC_ROOTS:
        return original[idx + 1]
    return fallback


def normal(path):
    return os.path.normcase(os.path.abspath(path))


def within(path, root):
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


class Judge:
    def __init__(self):
        env = os.environ
        home = Path.home()
        self.now = time.time()
        self.now_ns = int(self.now * 1_000_000_000)
        self.windows = normal(env.get('WINDIR', r'C:\Windows'))
        self.red_roots = [(normal(env[key]), t(label_key)) for key, label_key in (
            ('WINDIR', 'verdict.root.windir'), ('ProgramFiles', 'verdict.root.program_files'),
            ('ProgramFiles(x86)', 'verdict.root.program_files'), ('ProgramW6432', 'verdict.root.program_files')) if env.get(key)]
        local = normal(env.get('LOCALAPPDATA') or home / 'AppData' / 'Local')
        self.red_roots += [(os.path.join(local, 'programs'), t('verdict.root.user_programs')),
                           (os.path.join(local, 'microsoft', 'windowsapps'), t('verdict.root.store_apps')),
                           (os.path.join(local, 'packages'), t('verdict.root.store_data'))]
        self.program_data = normal(env.get('ProgramData', r'C:\ProgramData'))
        self.appdata = normal(home / 'AppData')
        self.personal = {normal(home / name): key for name, key in (
            ('Documents', 'documents'), ('Desktop', 'desktop'), ('Videos', 'videos'), ('Pictures', 'pictures'),
            ('Music', 'music'), ('Downloads', 'downloads'))}
        # Downloads is often moved to another drive (for example D:\Download).
        self.personal = {normal(windows.downloads_folder()): 'downloads', **self.personal}
        self.shader_target = cleaners.BY_KEY['shader_cache']
        self.shader_roots = tuple(normal(path) for path in cleaners.configured_paths(self.shader_target))
        self.green_roots, self.amber_roots = [], []
        for target in cleaners.CATALOG:
            if target.safety == cleaners.INFO or target.key in ('recyclebin', 'shader_cache'):
                continue
            bucket = self.green_roots if target.safety == cleaners.SAFE else self.amber_roots
            for path, _ in cleaners.resolve(target):
                bucket.append((normal(path), target))
        self.folder = lru_cache(maxsize=16384)(self._folder)

        # Pre-cache static translation strings for hot-path judge() calls.
        self._t_red_reason = t('verdict.red_reason')
        self._t_game_reason = t('verdict.game_reason')
        self._t_appdata_what = t('verdict.appdata_what')
        self._t_appdata_reason = t('verdict.appdata_reason')
        self._t_fallback_reason = t('verdict.fallback_reason')
        self._t_other_label = type_label('other')
        self._t_cloud_suffix = t('verdict.cloud_suffix')
        self._t_media_reason = t('verdict.personal_media_reason')
        self._t_archive_reason = t('verdict.archive_reason')
        self._t_db_reason = t('verdict.db_reason')
        self._t_dep_reason = t('verdict.dep_reason')
        self._t_build_what = t('verdict.build_what')
        self._t_build_reason = t('verdict.build_reason')
        self._t_pycache_what = t('verdict.pycache_what')
        self._t_pycache_reason = t('verdict.pycache_reason')
        self._t_dmp_what = t('verdict.dmp_what')
        self._t_dmp_reason = t('verdict.dmp_reason')
        self._t_tmp_what = t('verdict.tmp_what')
        self._t_tmp_reason = t('verdict.tmp_reason')
        self._t_log_what = t('verdict.log_what')
        self._t_log_reason = t('verdict.log_reason')
        self._t_installer_what = t('verdict.installer_what')
        self._t_installer_reason = t('verdict.installer_reason')
        self._t_backup_what = t('verdict.backup_what')
        self._t_backup_reason = t('verdict.backup_reason')
        self._t_ai_model_what = t('verdict.ai_model_what')
        self._t_ai_model_reason = t('verdict.ai_model_reason')
        self._t_vm_what = t('verdict.vm_what')
        self._t_vm_reason = t('verdict.vm_reason')
        self._t_docker_what = t('verdict.docker_what')
        self._t_docker_reason = t('verdict.docker_reason')
        self._t_wsl_what = t('verdict.wsl_what')
        self._t_wsl_reason = t('verdict.wsl_reason')
        self._t_outlook_what = t('verdict.outlook_what')
        self._t_outlook_pst_reason = t('verdict.outlook_pst_reason')
        self._t_outlook_ost_reason = t('verdict.outlook_ost_reason')
        self._t_ollama_what = t('verdict.ollama_what')
        self._t_ollama_reason = t('verdict.ollama_reason')
        self._t_lmstudio_what = t('verdict.lmstudio_what')
        self._t_lmstudio_reason = t('verdict.lmstudio_reason')
        self._t_comfy_temp_what = t('verdict.comfy_temp_what')
        self._t_comfy_temp_reason = t('verdict.comfy_temp_reason')
        self._t_comfy_output_what = t('verdict.comfy_output_what')
        self._t_comfy_output_reason = t('verdict.comfy_output_reason')
        self._t_dl_installer_old = t('verdict.dl_installer_old')
        self._t_dl_archive_old = t('verdict.dl_archive_old')
        self._t_dl_installer_new = t('verdict.dl_installer_new')
        self._t_dl_archive_new = t('verdict.dl_archive_new')
        self._t_dl_new_reason = t('verdict.dl_new_reason')
        self._t_game_file_reason = t('verdict.game_file_reason')
        self._t_personal = {
            k: t(f'verdict.personal.{k}')
            for k in ('documents', 'desktop', 'videos', 'pictures', 'music', 'downloads')
        }
        self._t_type_labels = {c: t(f'verdict.type.{c}') for c in TYPE_CODES}

    def _folder(self, folder):
        """Facts about a folder that are the same for every file inside it."""
        location = normal(folder)
        original = Path(folder).parts
        parts = tuple(part.lower() for part in Path(location).parts[1:])
        info = {'parts': parts}
        if any(within(location, root) for root in self.shader_roots):
            info['cache'] = (AMBER, self.shader_target)
        else:
            for root, target in self.green_roots:
                if within(location, root):
                    info['cache'] = (GREEN, target)
                    break
            else:
                for root, target in self.amber_roots:
                    if within(location, root):
                        info['cache'] = (AMBER, target)
                        break
        for root, root_label in self.red_roots:
            if within(location, root):
                info['red'] = root_label
                break
        if 'red' not in info and within(location, self.program_data):
            info['red'] = t('verdict.root.program_data')
        if 'red' not in info and within(location, self.appdata):
            info['appdata'] = True
        for root, personal_key in self.personal.items():
            if within(location, root):
                info['personal'] = personal_key
                break
        info['cloud'] = any(part.startswith(CLOUD) for part in parts)
        for index, part in enumerate(parts):
            if part in DEPENDENCIES and 'dependency' not in info:
                info['dependency'] = t(DEPENDENCIES[part])
            platform = GAME_PLATFORMS.get(part)
            if platform and 'game' not in info and 'appdata' not in parts and not info.get('appdata'):
                subfolders = GAME_SUBFOLDERS.get(part, ())
                skip = 2 if index + 1 < len(parts) and parts[index + 1] in subfolders else 1
                position = index + 1 + skip
                title = original[position] if position < len(original) else ''
                info['game'] = t('verdict.game_titled', platform=platform, title=title) if title else t('verdict.game', platform=platform)
            if part == 'hub' and index and parts[index - 1] == 'huggingface' and len(parts) > index + 1:
                repo = parts[index + 1]
                if repo.startswith(('models--', 'datasets--', 'spaces--')):
                    kind, _, name = original[index + 2].partition('--')
                    info['hf'] = (t('ai.cat_dataset') if kind == 'datasets' else t('ai.cat_model'), name.replace('--', '/'))
            if part == 'models' and len(parts) > index + 1 and parts[index + 1] in COMFY_CATEGORIES:
                info['model_category'] = comfy_category_label(parts[index + 1])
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
        if 'game' not in info and 'appdata' not in parts and 'programdata' not in parts and not info.get('appdata') and not info.get('personal'):
            standalone_title = None
            for index, part in enumerate(parts):
                if part in STANDALONE_GAMES:
                    raw_title = original[index + 1]
                    standalone_title = raw_title[:-5] if part.endswith('_data') else raw_title
                    break
            if standalone_title is None and 'stagedbuilds' not in parts:
                if 'windowsnoeditor' in parts:
                    standalone_title = _standalone_game_title(parts, original, parts.index('windowsnoeditor'))
                else:
                    for index in range(1, len(parts)):
                        if parts[index] in ('paks', 'patchpaks', 'tagpatchpaks') and (
                                parts[index - 1] == 'content' or 'saved' in parts[:index]):
                            anchor = index - 1 if parts[index - 1] == 'content' else parts.index('saved')
                            standalone_title = _standalone_game_title(parts, original, anchor)
                            break
                    else:
                        for index in range(len(parts) - 1):
                            if (parts[index].endswith('_data')
                                    and not parts[index].startswith(_NON_GAME_DATA_PREFIXES)
                                    and parts[index + 1] in ('streamingassets', 'il2cpp_data', 'persistent', 'assetbundles')):
                                fallback = original[index + 1][:-5]
                                standalone_title = _standalone_game_title(parts, original, index, fallback=fallback)
                                break
            if standalone_title is not None:
                info['game'] = (t('verdict.game_standalone_titled', title=standalone_title)
                                if standalone_title else t('verdict.game_standalone'))
        return info

    def judge(self, path, meta, folder=None, name=None, ext=None, *, lower=None, info=None):
        """Return (kind, what, verdict, reason)."""
        path = os.fspath(path)
        name = name or os.path.basename(path)
        lower = name.lower() if lower is None else lower
        ext = os.path.splitext(lower)[1] if ext is None else ext
        kind_code = EXTENSIONS.get(ext, 'other')
        kind = kind_code
        if info is None:
            info = self.folder(folder or os.path.dirname(path))
        parts = info['parts']
        mtime_ns = getattr(meta, 'st_mtime_ns', None)
        age = (self.now_ns - mtime_ns) / DAY_NS if mtime_ns is not None else (self.now - meta.st_mtime) / DAY
        size = meta.st_size

        if lower in SYSTEM_FILES and len(parts) <= 1:
            what_key, reason_key = SYSTEM_FILES[lower]
            if lower == 'memory.dmp':
                return 'log', t(what_key), GREEN, t('verdict.sys.memory_dmp_reason')
            return 'system', t(what_key), RED, t(reason_key)
        if ext in ('.vhdx', '.vhd', '.avhdx') and 'docker' in parts:
            return kind, self._t_docker_what, RED, self._t_docker_reason
        if ext in ('.vhdx', '.vhd') and lower == 'ext4.vhdx':
            return kind, self._t_wsl_what, RED, self._t_wsl_reason
        if kind_code == 'vm':
            return kind, self._t_vm_what, RED, self._t_vm_reason
        if ext in ('.pst', '.ost'):
            return kind, self._t_outlook_what, RED if ext == '.pst' else AMBER, (
                self._t_outlook_pst_reason if ext == '.pst' else self._t_outlook_ost_reason)

        if 'hf' in info:
            kind_label, repo = info['hf']
            return 'model', t('verdict.hf_what', kind=kind_label, repo=repo), AMBER, t(
                'verdict.hf_reason', repo=repo, kind=kind_label)
        if info.get('ollama'):
            return 'model', self._t_ollama_what, AMBER, self._t_ollama_reason
        if 'cache' in info:
            v, target = info['cache']
            return 'cache', target.name, v, t('verdict.cache_reason', note=target.note)
        if info.get('comfy') == 'temp':
            return kind, self._t_comfy_temp_what, GREEN, self._t_comfy_temp_reason
        if info.get('comfy') == 'output':
            return kind, self._t_comfy_output_what, AMBER, self._t_comfy_output_reason
        if 'model_category' in info and (ext in MODEL_EXT or kind_code == 'model'):
            return 'model', t('verdict.ai_model_cat_what', cat=info['model_category']), AMBER, t('verdict.ai_model_cat_reason')
        if info.get('lmstudio') and ext in MODEL_EXT:
            return 'model', self._t_lmstudio_what, AMBER, self._t_lmstudio_reason
        if 'game' in info:
            return 'game', info['game'], RED, self._t_game_reason
        if 'pycache' in info or ext in ('.pyc', '.pyo'):
            return 'code', self._t_pycache_what, GREEN, self._t_pycache_reason
        if 'dependency' in info:
            return kind, t('verdict.dep_what', dep=info['dependency']), RED, self._t_dep_reason
        if 'red' in info:
            return kind, info['red'], RED, self._t_red_reason
        if ext in ('.dmp', '.mdmp', '.hdmp'):
            return 'log', self._t_dmp_what, GREEN, self._t_dmp_reason
        if ext in BUILD_EXT or 'build' in info and ext in ('.dll', '.exe', '.lib', '.a', '.so', '.jar', '.class', '.map'):
            return 'code', self._t_build_what, GREEN, self._t_build_reason
        if (ext in ('.tmp', '.temp') or lower.startswith('~$')) and age > 7:
            return 'cache', self._t_tmp_what, GREEN, self._t_tmp_reason
        if ext in ('.log', '.etl') and size >= 50 * 1024 ** 2:
            return 'log', self._t_log_what, GREEN, self._t_log_reason
        if info.get('appdata'):
            return kind, self._t_appdata_what, RED, self._t_appdata_reason
        if info.get('personal') == 'downloads' and kind_code in ('installer', 'archive'):
            if age > 30:
                what = self._t_dl_installer_old if kind_code == 'installer' else self._t_dl_archive_old
                return kind, what, GREEN, t('verdict.dl_old_reason', days=int(age))
            what = self._t_dl_installer_new if kind_code == 'installer' else self._t_dl_archive_new
            return kind, what, AMBER, self._t_dl_new_reason
        if ext in MODEL_EXT and size >= 100 * 1024 ** 2:
            return 'model', self._t_ai_model_what, AMBER, self._t_ai_model_reason
        if ext in ('.iso', '.img') or kind_code == 'installer' and ext != '.exe':
            return kind, self._t_installer_what, AMBER, self._t_installer_reason
        if kind_code == 'backup':
            return kind, self._t_backup_what, AMBER, self._t_backup_reason
        cloud = self._t_cloud_suffix if info['cloud'] else ''
        if kind_code == 'game':
            return 'game', t('verdict.game_file_what', cloud=cloud), AMBER, self._t_game_file_reason
        if kind_code in MEDIA:
            return kind, t('verdict.personal_media_what', kind=self._t_type_labels.get(kind_code, kind_code), cloud=cloud), AMBER, self._t_media_reason
        if kind_code == 'archive':
            return kind, t('verdict.archive_what', cloud=cloud), AMBER, self._t_archive_reason
        if kind_code == 'db':
            return kind, t('verdict.db_what', cloud=cloud), AMBER, self._t_db_reason
        personal_key = info.get('personal')
        location = self._t_personal.get(personal_key, self._t_other_label) if personal_key else self._t_other_label
        return kind, f'{location}{cloud}', AMBER, self._t_fallback_reason

    def export_config(self):
        """Export resolved roots and localized strings for the native Rust scanner."""
        return {
            'shader_roots': list(self.shader_roots),
            'shader_name': self.shader_target.name,
            'shader_reason': t('verdict.cache_reason', note=self.shader_target.note),
            'green_roots': [
                {'root': root, 'name': target.name, 'reason': t('verdict.cache_reason', note=target.note)}
                for root, target in self.green_roots
            ],
            'amber_roots': [
                {'root': root, 'name': target.name, 'reason': t('verdict.cache_reason', note=target.note)}
                for root, target in self.amber_roots
            ],
            'red_roots': [{'root': root, 'label': lbl} for root, lbl in self.red_roots],
            'program_data': self.program_data,
            'program_data_label': t('verdict.root.program_data'),
            'appdata': self.appdata,
            'personal': [{'root': root, 'label': key} for root, key in self.personal.items()],
            'strings': {
                'red_reason': self._t_red_reason,
                'game_reason': self._t_game_reason,
                'appdata_what': self._t_appdata_what,
                'appdata_reason': self._t_appdata_reason,
                'fallback_reason': self._t_fallback_reason,
                'other_label': self._t_other_label,
                'cloud_suffix': self._t_cloud_suffix,
                'media_reason': self._t_media_reason,
                'archive_reason': self._t_archive_reason,
                'db_reason': self._t_db_reason,
                'dep_reason': self._t_dep_reason,
                'build_what': self._t_build_what,
                'build_reason': self._t_build_reason,
                'pycache_what': self._t_pycache_what,
                'pycache_reason': self._t_pycache_reason,
                'dmp_what': self._t_dmp_what,
                'dmp_reason': self._t_dmp_reason,
                'tmp_what': self._t_tmp_what,
                'tmp_reason': self._t_tmp_reason,
                'log_what': self._t_log_what,
                'log_reason': self._t_log_reason,
                'installer_what': self._t_installer_what,
                'installer_reason': self._t_installer_reason,
                'backup_what': self._t_backup_what,
                'backup_reason': self._t_backup_reason,
                'ai_model_what': self._t_ai_model_what,
                'ai_model_reason': self._t_ai_model_reason,
                'vm_what': self._t_vm_what,
                'vm_reason': self._t_vm_reason,
                'docker_what': self._t_docker_what,
                'docker_reason': self._t_docker_reason,
                'wsl_what': self._t_wsl_what,
                'wsl_reason': self._t_wsl_reason,
                'outlook_what': self._t_outlook_what,
                'outlook_pst_reason': self._t_outlook_pst_reason,
                'outlook_ost_reason': self._t_outlook_ost_reason,
                'ollama_what': self._t_ollama_what,
                'ollama_reason': self._t_ollama_reason,
                'lmstudio_what': self._t_lmstudio_what,
                'lmstudio_reason': self._t_lmstudio_reason,
                'comfy_temp_what': self._t_comfy_temp_what,
                'comfy_temp_reason': self._t_comfy_temp_reason,
                'comfy_output_what': self._t_comfy_output_what,
                'comfy_output_reason': self._t_comfy_output_reason,
                'dl_installer_old': self._t_dl_installer_old,
                'dl_archive_old': self._t_dl_archive_old,
                'dl_installer_new': self._t_dl_installer_new,
                'dl_archive_new': self._t_dl_archive_new,
                'dl_new_reason': self._t_dl_new_reason,
                'game_file_reason': self._t_game_file_reason,
                'hf_what_tpl': t('verdict.hf_what', kind='{kind}', repo='{repo}'),
                'hf_reason_tpl': t('verdict.hf_reason', kind='{kind}', repo='{repo}'),
                'hf_cat_model': t('ai.cat_model'),
                'hf_cat_dataset': t('ai.cat_dataset'),
                'ai_model_cat_what_tpl': t('verdict.ai_model_cat_what', cat='{cat}'),
                'ai_model_cat_reason': t('verdict.ai_model_cat_reason'),
                'game_titled_tpl': t('verdict.game_titled', platform='{platform}', title='{title}'),
                'game_tpl': t('verdict.game', platform='{platform}'),
                'game_standalone_titled_tpl': t('verdict.game_standalone_titled', title='{title}'),
                'game_standalone': t('verdict.game_standalone'),
                'dep_what_tpl': t('verdict.dep_what', dep='{dep}'),
                'dl_old_reason_tpl': t('verdict.dl_old_reason', days='{days}'),
                'game_file_what_tpl': t('verdict.game_file_what', cloud='{cloud}'),
                'personal_media_what_tpl': t('verdict.personal_media_what', kind='{kind}', cloud='{cloud}'),
                'archive_what_tpl': t('verdict.archive_what', cloud='{cloud}'),
                'db_what_tpl': t('verdict.db_what', cloud='{cloud}'),
                'personal_labels': dict(self._t_personal),
                'type_labels': dict(self._t_type_labels),
                'dep_labels': {k: t(v) for k, v in DEPENDENCIES.items()},
                'comfy_cat_labels': {k: comfy_category_label(k) for k in COMFY_CATEGORIES},
                'system_files': {
                    k: {
                        'what': t(what_key),
                        'reason': t('verdict.sys.memory_dmp_reason') if reason_key is None else t(reason_key),
                    }
                    for k, (what_key, reason_key) in SYSTEM_FILES.items()
                },
            },
        }


def describe(what, v):
    code = normalize(v)
    return f'{"🟢" if code == GREEN else "🟠" if code == AMBER else "🔴"} {what}'
