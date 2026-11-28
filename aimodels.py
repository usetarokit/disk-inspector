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
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

import comfy
import engine
from cleaners import NO_WINDOW, cleanup_identity, locked_path, unsafe
from i18n import t
from projects import folder_size
from verdict import comfy_category_label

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
    digest: str = ''
    file_id: tuple = ()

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
            cat_map = {'models': t('ai.cat_model'), 'datasets': t('ai.cat_dataset'), 'spaces': t('ai.cat_space')}
            emit(Model('Hugging Face', repo.replace('--', '/'), cat_map[kind],
                       size, newest(os.path.join(entry.path, 'snapshots')) or newest(entry.path), entry.path,
                       note=t('ai.note_hf')))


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
                           note=t('ai.note_ollama', tag=f'{label}:{tag}', root=root),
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
                               note=t('ai.note_lmstudio')))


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
            category = comfy_category_label(folder) or (relative[0] if len(relative) > 1 else t('ai.cat_model'))
            emit(Model('ComfyUI / SD', Path(path).name, category, meta.st_size, meta.st_mtime, path,
                       note=t('ai.note_comfy', root=root)))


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
            emit(Model('PyTorch Hub', entry.name, t('ai.cat_pretrained'), meta.st_size, meta.st_mtime, entry.path,
                       note=t('ai.note_torch')))


def find(drives, cancel, emit, progress, image_roots=None):
    """Emit every model found, verifying candidate duplicate files by full hash."""
    found = []

    def keep(model):
        found.append(model)

    steps = (('Hugging Face', lambda: huggingface(cancel, keep)),
             ('Ollama', lambda: ollama(drives, cancel, keep)),
             ('LM Studio', lambda: lmstudio(cancel, keep)),
             ('ComfyUI / Stable Diffusion', lambda: image_models(
                 image_roots if image_roots is not None else comfy.discover(drives)[0], cancel, keep)),
             ('PyTorch Hub', lambda: torch_hub(cancel, keep)))
    for label, step in steps:
        if cancel.is_set():
            break
        progress(t('ai.searching', label=label))
        step()
    # Overlapping search roots can inventory the same file more than once.
    unique_models = {}
    for model in found:
        key = (model.remove, os.path.normcase(os.path.abspath(model.path)))
        unique_models.setdefault(key, model)
    found = list(unique_models.values())
    groups = defaultdict(list)
    for model in found:
        if model.remove == 'recycle' and os.path.isfile(model.path):
            groups[(Path(model.path).name.lower(), model.size)].append(model)
    try:
        for copies in groups.values():
            if len(copies) < 2:
                continue
            for model in copies:
                if cancel.is_set():
                    raise engine.Cancelled
                progress(t('ai.hashing', name=model.name))
                try:
                    model.digest, model.file_id = file_digest(model, cancel)
                except OSError:
                    continue
    except engine.Cancelled:
        pass
    mark_duplicates(found)
    for model in found:
        emit(model)


def file_digest(model, cancel):
    meta = engine.checked_stat(model.path, parents=True)
    if not stat.S_ISREG(meta.st_mode) or meta.st_size != model.size:
        raise OSError(t('engine.err.changed_since_scan'))
    size, mtime, ctime = engine.snapshot(meta)
    row = {'path': model.path, 'size': size, 'mtime': mtime, 'ctime': ctime}
    digest, identity, _ = engine.fingerprint(row, cancel, True)
    if meta.st_ino and identity != (meta.st_dev, meta.st_ino):
        raise OSError(t('engine.err.replaced_during_compare'))
    return f'{engine.fingerprint_algorithm()}:{digest}', identity


def duplicate_groups(models):
    groups = defaultdict(list)
    for model in models:
        if model.remove == 'recycle' and model.digest and model.file_id:
            groups[(Path(model.path).name.casefold(), model.size, model.digest)].append(model)
    return groups


def mark_duplicates(models):
    for model in models:
        model.duplicate_of = ''
    for copies in duplicate_groups(models).values():
        copies.sort(key=lambda model: (model.mtime, os.path.normcase(model.path)))
        identities = {tuple(copies[0].file_id)}
        for copy in copies[1:]:
            if tuple(copy.file_id) not in identities:
                copy.duplicate_of = copies[0].path
                identities.add(tuple(copy.file_id))


def load_inventory(data):
    """Models from a saved search, or None if there is no usable one.

    Version 2 is {'version': 2, 'models': [...]}. Searches saved before 0.3.1 are a bare list without
    content digests; their sizes and paths are still good, and mark_duplicates leaves them unmarked
    because nothing about them was verified."""
    if isinstance(data, dict) and data.get('version') == 2:
        rows = data.get('models')
    else:
        rows = data
    if not isinstance(rows, list):
        return None
    models = []
    for values in rows:
        try:
            models.append(Model(**values))
        except TypeError:
            continue
    mark_duplicates(models)
    return models


@contextmanager
def verified_removal(model, copies, selected, cancel):
    """Keep a separate, verified copy open while the selected model is recycled."""
    before = engine.checked_stat(model.path, parents=True)
    digest, identity = file_digest(model, cancel)
    if digest != model.digest:
        raise OSError(t('engine.err.changed_since_scan'))
    for copy in copies:
        if os.path.normcase(copy.path) in selected or tuple(copy.file_id) == identity:
            continue
        with ExitStack() as stack:
            try:
                meta = engine.checked_stat(copy.path, parents=True)
                stack.enter_context(locked_path(copy.path, cleanup_identity(copy.path, meta)))
                kept_digest, kept_identity = file_digest(copy, cancel)
            except OSError:
                continue
            if kept_digest == digest and kept_identity != identity:
                current = engine.checked_stat(model.path, parents=True)
                if (engine.snapshot(current) != engine.snapshot(before)
                        or (current.st_dev, current.st_ino) != identity):
                    raise OSError(t('engine.err.changed_since_scan'))
                if cancel.is_set():
                    raise engine.Cancelled
                yield
                return
    raise OSError(t('dialog.err_keep_one_copy'))


def remove_ollama(model):
    tool = shutil.which('ollama')
    if not tool:
        raise OSError(t('ai.err_no_ollama'))
    done = subprocess.run([tool, 'rm', model.extra['tag']], capture_output=True, text=True, timeout=300,
                          creationflags=NO_WINDOW, errors='replace')
    if done.returncode:
        raise OSError((done.stderr or done.stdout).strip() or t('ai.err_ollama_code', code=done.returncode))
