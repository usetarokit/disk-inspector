"""Inventory of local AI models, one row per model rather than per file.

Sources: Hugging Face cache, Ollama, LM Studio, ComfyUI / Stable Diffusion model
folders and PyTorch Hub checkpoints. Ollama models are removed with `ollama rm`
because their blobs are shared between tags; everything else goes to the Recycle Bin.
"""

import json
import os
import shutil
import stat
import subprocess
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path

import comfy
from cleaners import NO_WINDOW, unsafe
from projects import folder_size
from verdict import COMFY_CATEGORIES

MODEL_EXT = {'.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.gguf', '.onnx', '.bin', '.ggml'}
MIN_FILE = 10 * 1024 ** 2


@dataclass
class Model:
    source: str
    name: str
    category: str
    size: int
    mtime: float
    path: str
    remove: str = 'recycle'
    note: str = ''
    duplicate_of: str = ''
    extra: dict = field(default_factory=dict)

    def to_json(self):
        return asdict(self)


def exists(path):
    try:
        return os.path.isdir(path)
    except OSError:
        return False


def unique(paths):
    seen, result = set(), []
    for path in paths:
        if not path:
            continue
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen and exists(path):
            seen.add(key)
            result.append(os.path.abspath(path))
    return result


def newest(path):
    latest = 0
    try:
        latest = os.stat(path).st_mtime
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    latest = max(latest, entry.stat(follow_symlinks=False).st_mtime)
                except OSError:
                    continue
    except OSError:
        pass
    return latest


def huggingface_roots():
    home = Path.home()
    env = os.environ
    return unique([env.get('HF_HUB_CACHE'), env.get('HUGGINGFACE_HUB_CACHE'),
                   os.path.join(env['HF_HOME'], 'hub') if env.get('HF_HOME') else None,
                   str(home / '.cache' / 'huggingface' / 'hub')])


def huggingface(cancel, emit):
    for root in huggingface_roots():
        try:
            entries = sorted(os.scandir(root), key=lambda entry: entry.name)
        except OSError:
            continue
        for entry in entries:
            if cancel.is_set():
                return
            kind, _, repo = entry.name.partition('--')
            if kind not in ('models', 'datasets', 'spaces') or not entry.is_dir(follow_symlinks=False):
                continue
            size, files = folder_size(entry.path, cancel)
            if not size:
                continue
            emit(Model('Hugging Face', repo.replace('--', '/'), {'models': '模型', 'datasets': '資料集', 'spaces': 'Space'}[kind],
                       size, newest(os.path.join(entry.path, 'snapshots')) or newest(entry.path), entry.path,
                       note='Hugging Face 下載快取。刪除後，程式下次載入這個模型時會重新下載。'))


def ollama_roots(drives):
    home = Path.home()
    candidates = [os.environ.get('OLLAMA_MODELS'), str(home / '.ollama' / 'models')]
    for drive in drives:
        candidates += [os.path.join(drive, 'Ollama'), os.path.join(drive, 'Ollama', 'models'),
                       os.path.join(drive, 'ollama-models'), os.path.join(drive, 'AI', 'Ollama')]
    return [path for path in unique(candidates) if exists(os.path.join(path, 'manifests'))]


def ollama(drives, cancel, emit):
    for root in ollama_roots(drives):
        manifests = os.path.join(root, 'manifests')
        for base, _, files in os.walk(manifests):
            for tag in files:
                if cancel.is_set():
                    return
                path = os.path.join(base, tag)
                parts = Path(os.path.relpath(path, manifests)).parts
                if len(parts) < 4:
                    continue
                registry, namespace, name = parts[0], parts[1], parts[2]
                try:
                    with open(path, encoding='utf-8') as stream:
                        manifest = json.load(stream)
                    size = sum(layer.get('size', 0) for layer in manifest.get('layers', []))
                    mtime = os.stat(path).st_mtime
                except (OSError, ValueError):
                    continue
                label = name if namespace == 'library' and registry == 'registry.ollama.ai' else (
                    f'{namespace}/{name}' if registry == 'registry.ollama.ai' else f'{registry}/{namespace}/{name}')
                emit(Model('Ollama', f'{label}:{tag}', 'LLM', size, mtime, path, remove='ollama',
                           note=f'用 ollama rm {label}:{tag} 移除；和其他標籤共用的資料會保留。模型資料夾：{root}',
                           extra={'tag': f'{label}:{tag}'}))


def lmstudio_roots():
    home = Path.home()
    candidates = []
    for settings in (home / '.lmstudio' / 'settings.json', home / '.cache' / 'lm-studio' / 'settings.json'):
        try:
            candidates.append(json.loads(settings.read_text(encoding='utf-8')).get('downloadsFolder'))
        except (OSError, ValueError, AttributeError):
            continue
    candidates += [str(home / '.lmstudio' / 'models'), str(home / '.cache' / 'lm-studio' / 'models')]
    return unique(candidates)


def lmstudio(cancel, emit):
    for root in lmstudio_roots():
        try:
            publishers = [entry for entry in os.scandir(root) if entry.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        for publisher in publishers:
            if publisher.name.lower() in ('manifests', 'blobs'):  # An Ollama store can share the folder.
                continue
            try:
                models = [entry for entry in os.scandir(publisher.path) if entry.is_dir(follow_symlinks=False)]
            except OSError:
                continue
            for model in models:
                if cancel.is_set():
                    return
                size, files = folder_size(model.path, cancel)
                if size:
                    emit(Model('LM Studio', f'{publisher.name}/{model.name}', 'LLM', size, newest(model.path), model.path,
                               note='LM Studio 下載的模型。也可以在 LM Studio 的 My Models 刪除。'))


def model_files(root, cancel):
    stack = [root]
    while stack and not cancel.is_set():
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
                        if entry.name.lower() not in ('.git', '__pycache__', '.cache', 'node_modules'):
                            stack.append(entry.path)
                    elif os.path.splitext(entry.name)[1].lower() in MODEL_EXT and meta.st_size >= MIN_FILE:
                        yield entry.path, meta
        except OSError:
            continue


def image_models(roots, cancel, emit):
    for root in roots:
        for path, meta in model_files(root, cancel):
            relative = Path(os.path.relpath(path, root)).parts
            folder = relative[0].lower() if len(relative) > 1 else ''
            category = COMFY_CATEGORIES.get(folder, relative[0] if len(relative) > 1 else '模型')
            emit(Model('ComfyUI／SD', Path(path).name, category, meta.st_size, meta.st_mtime, path,
                       note=f'模型資料夾：{root}。可到「ComfyUI 模型」頁核對有沒有工作流在用。'))


def torch_hub(cancel, emit):
    home = os.environ.get('TORCH_HOME') or str(Path.home() / '.cache' / 'torch')
    folder = os.path.join(home, 'hub', 'checkpoints')
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        if cancel.is_set():
            return
        try:
            meta = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(meta.st_mode) and meta.st_size >= MIN_FILE:
            emit(Model('PyTorch Hub', entry.name, '預訓練權重', meta.st_size, meta.st_mtime, entry.path,
                       note='torchvision／timm 等自動下載的權重，刪除後會重新下載。'))


def find(drives, cancel, emit, progress, image_roots=None):
    """Emit every model found. Duplicates (same file name and size) are marked at the end."""
    found = []

    def keep(model):
        found.append(model)

    steps = (('Hugging Face', lambda: huggingface(cancel, keep)),
             ('Ollama', lambda: ollama(drives, cancel, keep)),
             ('LM Studio', lambda: lmstudio(cancel, keep)),
             ('ComfyUI／Stable Diffusion', lambda: image_models(
                 image_roots if image_roots is not None else comfy.discover(drives)[0], cancel, keep)),
             ('PyTorch Hub', lambda: torch_hub(cancel, keep)))
    for label, step in steps:
        if cancel.is_set():
            break
        progress(f'正在尋找 {label} 模型…')
        step()
    groups = defaultdict(list)
    for model in found:
        if model.remove == 'recycle' and os.path.isfile(model.path):
            groups[(Path(model.path).name.lower(), model.size)].append(model)
    for copies in groups.values():
        if len(copies) > 1:
            copies.sort(key=lambda model: model.mtime)
            for copy in copies[1:]:
                copy.duplicate_of = copies[0].path
    for model in found:
        emit(model)


def remove_ollama(model):
    tool = shutil.which('ollama')
    if not tool:
        raise OSError('找不到 ollama 指令，請在 Ollama 內移除')
    done = subprocess.run([tool, 'rm', model.extra['tag']], capture_output=True, text=True, timeout=300,
                          creationflags=NO_WINDOW, errors='replace')
    if done.returncode:
        raise OSError((done.stderr or done.stdout).strip() or f'ollama rm 結束代碼 {done.returncode}')
