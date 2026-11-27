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
LEGACY_VERDICTS = {'可刪除': GREEN, '看情況': AMBER, '不能刪': RED}
LEVEL = {GREEN: 'green', AMBER: 'amber', RED: 'red'}
DAY = 86400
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
    return t(f'verdict.type.{code}')


SYSTEM_FILES = {
    'pagefile.sys': ('verdict.sys.pagefile_what', 'verdict.sys.pagefile_reason'),
    'swapfile.sys': ('verdict.sys.swapfile_what', 'verdict.sys.swapfile_reason'),
    'hiberfil.sys': ('verdict.sys.hiberfil_what', 'verdict.sys.hiberfil_reason'),
    'memory.dmp': ('verdict.sys.memory_dmp_what', None),
}
GAMES = (('steamapps', 'Steam'), ('epic games', 'Epic'), ('xboxgames', 'Xbox'),
         ('riot games', 'Riot'), ('gog galaxy', 'GOG'), ('ea games', 'EA'),
         ('ubisoft game launcher', 'Ubisoft'), ('battle.net', 'Battle.net'), ('hoyoplay', 'HoYoPlay'))
DEPENDENCIES = {'node_modules': 'verdict.dep.node_modules', 'site-packages': 'verdict.dep.site_packages',
                '.git': 'verdict.dep.git', '.venv': 'verdict.dep.venv', 'venv': 'verdict.dep.venv',
                'vendor': 'verdict.dep.vendor'}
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
            for marker, platform in GAMES:
                if part == marker and 'game' not in info:
                    skip = 2 if marker == 'steamapps' and parts[index + 1:index + 2] == ('common',) else 1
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
        return info

    def judge(self, path, meta, folder=None, name=None, ext=None):
        """Return (kind, what, verdict, reason)."""
        path = os.fspath(path)
        name = name or os.path.basename(path)
        lower = name.lower()
        ext = os.path.splitext(lower)[1] if ext is None else ext
        kind_code = EXTENSIONS.get(ext, 'other')
        kind = type_label(kind_code)
        info = self.folder(folder or os.path.dirname(path))
        parts = info['parts']
        age = (self.now - meta.st_mtime) / DAY
        size = meta.st_size

        if lower in SYSTEM_FILES and len(parts) <= 1:
            what_key, reason_key = SYSTEM_FILES[lower]
            if lower == 'memory.dmp':
                return type_label('log'), t(what_key), GREEN, t('verdict.sys.memory_dmp_reason')
            return type_label('system'), t(what_key), RED, t(reason_key)
        if ext in ('.vhdx', '.vhd', '.avhdx') and 'docker' in parts:
            return kind, t('verdict.docker_what'), RED, t('verdict.docker_reason')
        if ext in ('.vhdx', '.vhd') and lower == 'ext4.vhdx':
            return kind, t('verdict.wsl_what'), RED, t('verdict.wsl_reason')
        if kind_code == 'vm':
            return kind, t('verdict.vm_what'), RED, t('verdict.vm_reason')
        if ext in ('.pst', '.ost'):
            return kind, t('verdict.outlook_what'), RED if ext == '.pst' else AMBER, (
                t('verdict.outlook_pst_reason') if ext == '.pst' else t('verdict.outlook_ost_reason'))

        if 'hf' in info:
            kind_label, repo = info['hf']
            return type_label('model'), t('verdict.hf_what', kind=kind_label, repo=repo), AMBER, t(
                'verdict.hf_reason', repo=repo, kind=kind_label)
        if info.get('ollama'):
            return type_label('model'), t('verdict.ollama_what'), AMBER, t('verdict.ollama_reason')
        if 'cache' in info:
            v, target = info['cache']
            return type_label('cache'), target.name, v, t('verdict.cache_reason', note=target.note)
        if info.get('comfy') == 'temp':
            return kind, t('verdict.comfy_temp_what'), GREEN, t('verdict.comfy_temp_reason')
        if info.get('comfy') == 'output':
            return kind, t('verdict.comfy_output_what'), AMBER, t('verdict.comfy_output_reason')
        if 'model_category' in info and (ext in MODEL_EXT or kind_code == 'model'):
            return type_label('model'), t('verdict.ai_model_cat_what', cat=info['model_category']), AMBER, t('verdict.ai_model_cat_reason')
        if info.get('lmstudio') and ext in MODEL_EXT:
            return type_label('model'), t('verdict.lmstudio_what'), AMBER, t('verdict.lmstudio_reason')
        if 'pycache' in info or ext in ('.pyc', '.pyo'):
            return type_label('code'), t('verdict.pycache_what'), GREEN, t('verdict.pycache_reason')
        if 'dependency' in info:
            return kind, t('verdict.dep_what', dep=info['dependency']), RED, t('verdict.dep_reason')
        if 'game' in info:
            return kind, info['game'], RED, t('verdict.game_reason')
        if 'red' in info:
            return kind, info['red'], RED, t('verdict.red_reason')
        if ext in ('.dmp', '.mdmp', '.hdmp'):
            return type_label('log'), t('verdict.dmp_what'), GREEN, t('verdict.dmp_reason')
        if ext in BUILD_EXT or 'build' in info and ext in ('.dll', '.exe', '.lib', '.a', '.so', '.jar', '.class', '.map'):
            return type_label('code'), t('verdict.build_what'), GREEN, t('verdict.build_reason')
        if (ext in ('.tmp', '.temp') or lower.startswith('~$')) and age > 7:
            return type_label('cache'), t('verdict.tmp_what'), GREEN, t('verdict.tmp_reason')
        if ext in ('.log', '.etl') and size >= 50 * 1024 ** 2:
            return type_label('log'), t('verdict.log_what'), GREEN, t('verdict.log_reason')
        if info.get('appdata'):
            return kind, t('verdict.appdata_what'), RED, t('verdict.appdata_reason')
        if info.get('personal') == 'downloads' and kind_code in ('installer', 'archive'):
            if age > 30:
                what_key = 'verdict.dl_installer_old' if kind_code == 'installer' else 'verdict.dl_archive_old'
                return kind, t(what_key), GREEN, t('verdict.dl_old_reason', days=int(age))
            what_key = 'verdict.dl_installer_new' if kind_code == 'installer' else 'verdict.dl_archive_new'
            return kind, t(what_key), AMBER, t('verdict.dl_new_reason')
        if ext in MODEL_EXT and size >= 100 * 1024 ** 2:
            return type_label('model'), t('verdict.ai_model_what'), AMBER, t('verdict.ai_model_reason')
        if ext in ('.iso', '.img') or kind_code == 'installer' and ext != '.exe':
            return kind, t('verdict.installer_what'), AMBER, t('verdict.installer_reason')
        if kind_code == 'backup':
            return kind, t('verdict.backup_what'), AMBER, t('verdict.backup_reason')
        cloud = t('verdict.cloud_suffix') if info['cloud'] else ''
        if kind_code in MEDIA:
            return kind, t('verdict.personal_media_what', kind=kind, cloud=cloud), AMBER, t('verdict.personal_media_reason')
        if kind_code == 'archive':
            return kind, t('verdict.archive_what', cloud=cloud), AMBER, t('verdict.archive_reason')
        if kind_code == 'db':
            return kind, t('verdict.db_what', cloud=cloud), AMBER, t('verdict.db_reason')
        location = t(f'verdict.personal.{info["personal"]}') if info.get('personal') else type_label('other')
        return kind, f'{location}{cloud}', AMBER, t('verdict.fallback_reason')


def describe(what, v):
    code = normalize(v)
    return f'{"🟢" if code == GREEN else "🟠" if code == AMBER else "🔴"} {what}'
