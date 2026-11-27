"""Read-only audit of model filenames referenced by ComfyUI workflows."""

import json
import os
import re
import stat
import struct
import zlib
from collections import defaultdict
from pathlib import Path

from engine import Cancelled, checked_stat, normal, within
from i18n import t

STATUS_DIRECT = 'direct'
STATUS_AMBIGUOUS = 'ambiguous'
STATUS_UNUSED = 'unused'
STATUS_NO_WORKFLOWS = 'no_workflows'
STATUS_MISSING = 'missing'
LEGACY_STATUS = {
    '有直接引用': STATUS_DIRECT,
    '同名待核對': STATUS_AMBIGUOUS,
    '未找到直接引用': STATUS_UNUSED,
    '缺工作流證據': STATUS_NO_WORKFLOWS,
    '引用檔未找到': STATUS_MISSING,
}
STATUS_KEYS = {
    STATUS_DIRECT: 'comfy.status.direct',
    STATUS_AMBIGUOUS: 'comfy.status.ambiguous',
    STATUS_UNUSED: 'comfy.status.unused',
    STATUS_NO_WORKFLOWS: 'comfy.status.no_workflows',
    STATUS_MISSING: 'comfy.status.missing',
}


def normalize_status(value):
    return LEGACY_STATUS.get(value, value)


def status_label(value):
    code = normalize_status(value)
    key = STATUS_KEYS.get(code)
    return t(key) if key else value


MODEL_EXT = {'.safetensors', '.sft', '.ckpt', '.pt', '.pth', '.gguf', '.onnx', '.bin', '.pkl', '.patch'}
LIMIT = 16 * 1024 ** 2
VERSION = re.compile(r'^(.*?)[ ._-]v(?:er(?:sion)?)?([0-9]+(?:\.[0-9]+)*)$', re.I)
SCHEMA = '''CREATE TABLE IF NOT EXISTS models (
    id INTEGER PRIMARY KEY, path TEXT, name TEXT, status TEXT, size INTEGER,
    refs INTEGER, workflows TEXT, newer TEXT, reason TEXT
);'''


CATEGORY_FOLDERS = {'checkpoints', 'loras', 'vae', 'clip', 'unet', 'diffusion_models', 'text_encoders', 'controlnet',
                    'upscale_models', 'embeddings', 'clip_vision', 'ipadapter', 'stablediffusion', 'lora'}
YAML_PATH = re.compile(r'^\s*([A-Za-z0-9_\-]+)\s*:\s*["\']?([A-Za-z]:[\\/][^"\'#\r\n]*?)["\']?\s*$')


def is_dir(path):
    try:
        return Path(path).is_dir()
    except OSError:
        return False


def looks_like_models(path):
    try:
        names = {entry.name.lower() for entry in os.scandir(path) if entry.is_dir()}
    except OSError:
        return False
    return len(names & CATEGORY_FOLDERS) >= 2


def yaml_paths(path):
    """Absolute folders named in a ComfyUI extra_model_paths-style YAML file (no YAML library needed)."""
    found = []
    try:
        lines = Path(path).read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return found
    for line in lines:
        match = YAML_PATH.match(line)
        if not match:
            continue
        key, value = match[1].lower(), match[2].strip().rstrip('\\/')
        if key == 'base_path':
            found.append(('base', value))
        elif key != 'custom_nodes':
            found.append(('model', value))
    return found


def discover(drive_roots):
    """Find ComfyUI, ComfyUI Desktop and Stability Matrix layouts; return (model roots, workflow roots)."""
    home = Path.home()
    parents = [home, home / 'Documents', *map(Path, drive_roots)]
    models, workflows, installs = {}, {}, {}
    visited = set()

    def add(bucket, path):
        if is_dir(path):
            resolved = str(Path(path).resolve())
            bucket[normal(resolved)] = resolved

    def install(root):
        installs[normal(root)] = str(root)
        add(models, Path(root) / 'models')
        for name in ('user', 'workflows', 'output'):
            add(workflows, Path(root) / name)

    for parent in parents:
        roots = [(parent, 0)]
        while roots:
            root, depth = roots.pop()
            if normal(root) in visited:
                continue
            visited.add(normal(root))
            name = root.name.lower()
            if depth and name.startswith('comfyui'):
                install(root)
            if depth and name in ('data',) and is_dir(root / 'Packages'):
                # Stability Matrix: shared models in Data/Models, packages in Data/Packages/<name>.
                add(models, root / 'Models')
                try:
                    for package in (root / 'Packages').iterdir():
                        if package.name.lower().startswith('comfyui') and package.is_dir():
                            install(package)
                except OSError:
                    pass
            if depth == 1 and name in ('model', 'models', 'ai-models', 'sd-models') and looks_like_models(root):
                add(models, root)
            if depth < 3:
                try:
                    roots.extend((entry, depth + 1) for entry in root.iterdir() if entry.is_dir() and (
                        entry.name.lower().startswith(('comfyui', 'stabilitymatrix', 'stablematrix'))
                        or entry.name.lower() in ('data', 'model', 'models', 'ai-models', 'sd-models')
                        or depth == 0 and entry.name.lower() in ('ai', 'sd', 'stable-diffusion')))
                except OSError:
                    continue
    appdata = os.environ.get('APPDATA')
    configs = [Path(appdata) / 'ComfyUI' / 'extra_models_config.yaml'] if appdata else []
    configs += [Path(root) / 'extra_model_paths.yaml' for root in installs.values()]
    for config in configs:
        for kind, value in yaml_paths(config):
            if kind == 'base':
                if is_dir(Path(value) / 'models'):
                    install(Path(value))
                elif looks_like_models(value):
                    add(models, value)
            elif is_dir(value):
                add(models, value)
    # Drop roots nested inside another root so each file is counted once.
    model_roots = sorted(models.values(), key=len)
    model_roots = [path for index, path in enumerate(model_roots)
                   if not any(within(normal(path), normal(other)) for other in model_roots[:index])]
    return sorted(model_roots), sorted(workflows.values())


def candidates(roots, extensions, exclude, cancel, issue, alias=None):
    seen = set()
    for root in roots:
        try:
            if not stat.S_ISDIR(checked_stat(root, parents=True).st_mode):
                raise OSError(t('comfy.err.need_folder'))
        except OSError as error:
            issue(root, error)
            continue
        for base, dirs, files in os.walk(root, followlinks=False, onerror=lambda e: issue(e.filename, e)):
            if cancel.is_set():
                raise Cancelled
            allowed = []
            for name in dirs:
                if name.lower() in exclude:
                    continue
                path = os.path.join(base, name)
                try:
                    if stat.S_ISDIR(checked_stat(path).st_mode):
                        allowed.append(name)
                except OSError as error:
                    if alias is None or not alias(path):
                        issue(path, error)
            dirs[:] = allowed
            for name in files:
                if cancel.is_set():
                    raise Cancelled
                if Path(name).suffix.lower() not in extensions:
                    continue
                path = os.path.join(base, name)
                identity = normal(path)
                if identity not in seen:
                    seen.add(identity)
                    try:
                        meta = checked_stat(path)
                        if stat.S_ISREG(meta.st_mode):
                            yield path, meta
                    except OSError as error:
                        if alias is None or not alias(path):
                            issue(path, error)


def png_metadata(stream, size):
    if stream.read(8) != b'\x89PNG\r\n\x1a\n':
        raise ValueError(t('comfy.err.png_header'))
    while stream.tell() + 12 <= size:
        length, kind = struct.unpack('>I4s', stream.read(8))
        if stream.tell() + length + 4 > size:
            raise ValueError(t('comfy.err.png_incomplete'))
        if kind == b'IEND':
            return
        if kind not in (b'tEXt', b'iTXt', b'zTXt'):
            stream.seek(length + 4, os.SEEK_CUR)
            continue
        if length > LIMIT:
            raise ValueError(t('comfy.err.png_text_limit'))
        data = stream.read(length)
        stream.seek(4, os.SEEK_CUR)
        key, _, contents = data.partition(b'\0')
        if key not in (b'workflow', b'prompt'):
            continue
        compressed = kind == b'zTXt'
        if kind == b'zTXt':
            contents = contents[1:]
        elif kind == b'iTXt':
            flag = contents[0]
            _, _, contents = contents[2:].split(b'\0', 2)
            compressed = flag == 1
        if compressed:
            contents = zlib.decompressobj().decompress(contents, LIMIT + 1)
            if len(contents) > LIMIT:
                raise ValueError(t('comfy.err.png_decompress_limit'))
        yield json.loads(contents.decode('utf-8'), strict=False)


def reference_key(value):
    return value.replace('\\', '/').strip().casefold().removeprefix('./')


def model_strings(form):
    pending = [form]
    while pending:
        value = pending.pop()
        if isinstance(value, str) and len(value) < 2048 and '\n' not in value:
            key = reference_key(value)
            if not key.startswith(('http://', 'https://')) and Path(key).suffix in MODEL_EXT:
                yield key
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)


def workflow_models(document):
    if not isinstance(document, dict):
        return False, set()
    graph = document.get('workflow', document)
    prompt = document.get('prompt', document)
    graphs = [graph] if isinstance(graph, dict) else []
    values = []
    recognized = False
    while graphs:
        current = graphs.pop()
        nodes = current.get('nodes')
        if isinstance(nodes, list):
            recognized = True
            for node in nodes:
                if isinstance(node, dict):
                    values.append(node.get('widgets_values'))
                    properties = node.get('properties')
                    if isinstance(properties, dict) and isinstance(properties.get('models'), list):
                        values.append([model.get('name') for model in properties['models'] if isinstance(model, dict)])
        definitions = current.get('definitions')
        if isinstance(definitions, dict) and isinstance(definitions.get('subgraphs'), list):
            graphs.extend(item for item in definitions['subgraphs'] if isinstance(item, dict))
    if isinstance(prompt, dict):
        for item in prompt.values():
            if isinstance(item, dict) and 'class_type' in item and isinstance(item.get('inputs'), dict):
                recognized = True
                values.append(item['inputs'])
    return recognized, set(model_strings(values))


def audit(connection, model_roots, workflow_roots, cancel):
    issues = 0
    examples = []

    def issue(path, error):
        nonlocal issues
        issues += 1
        if len(examples) < 200:
            examples.append((path, str(error)))

    excluded = {'.git', 'node_modules', '.venv', '__pycache__'}
    model_index = defaultdict(set)
    versions = defaultdict(list)
    inventory = {}
    selected = [normal(root) for root in model_roots]
    aliases = []

    def alias(path):
        try:
            if getattr(os.lstat(path), 'st_reparse_tag', 0) not in (0xA0000003, 0xA000000C):
                return False
            target = os.readlink(path)
            if target.startswith('\\\\?\\'):
                target = target[4:]
            target = normal(os.path.join(os.path.dirname(path), target))
            if not any(within(target, root) for root in selected):
                issue(path, t('comfy.err.link_outside', target=target))
                return True
            folder = stat.S_ISDIR(checked_stat(target, parents=True).st_mode)
            aliases.append((path, target, folder))
            return True
        except OSError:
            return False

    def add_name(path, display):
        key = reference_key(display)
        model_index[key.rsplit('/', 1)[-1]].add((path, key))

    for path, meta in candidates(model_roots, MODEL_EXT, excluded, cancel, issue, alias):
        inventory[path] = (meta.st_size, meta.st_mtime)
        add_name(path, path)
        if version := VERSION.fullmatch(Path(path).stem):
            key = (normal(Path(path).parent), version[1].casefold(), Path(path).suffix.casefold())
            versions[key].append((tuple(map(int, version[2].split('.'))), path))
    canonical = {normal(path): path for path in inventory}
    for display, target, folder in aliases:
        if cancel.is_set():
            raise Cancelled
        if folder:
            for location, path in canonical.items():
                if within(location, target):
                    add_name(path, os.path.join(display, os.path.relpath(path, target)))
        elif target in canonical:
            add_name(canonical[target], display)
        else:
            issue(display, t('comfy.err.link_not_in_list', target=target))
    newer = {}
    for bucket in versions.values():
        latest, latest_path = max(bucket)
        for version, path in bucket:
            if version < latest:
                newer[path] = latest_path

    direct, ambiguous, missing = defaultdict(set), defaultdict(set), defaultdict(set)
    workflow_count = 0
    for path, meta in candidates(workflow_roots, {'.json', '.png'}, excluded | {'models'}, cancel, issue):
        try:
            checked_stat(path, parents=True)
            with open(path, 'rb') as stream:
                if path.lower().endswith('.png'):
                    documents = png_metadata(stream, meta.st_size)
                else:
                    data = stream.read(LIMIT + 1)
                    if len(data) > LIMIT:
                        raise ValueError(t('comfy.err.json_limit'))
                    # Some edited workflow exports have literal newlines inside prompt strings.
                    documents = (json.loads(data.decode('utf-8-sig'), strict=False),)
                recognized, keys = False, set()
                for document in documents:
                    recognized_doc, doc_keys = workflow_models(document)
                    recognized |= recognized_doc
                    keys.update(doc_keys)
            if recognized:
                workflow_count += 1
        except (OSError, ValueError, UnicodeError, struct.error, IndexError, zlib.error, RecursionError) as error:
            issue(path, error)
            continue
        for key in keys:
            names = model_index.get(key.rsplit('/', 1)[-1], ())
            matches = {model for model, display in names
                       if '/' not in key or display == key or display.endswith('/' + key)}
            if len(matches) == 1:
                direct[next(iter(matches))].add(path)
            elif matches:
                for model in matches:
                    ambiguous[model].add(path)
            else:
                missing[key].add(path)

    connection.execute(SCHEMA)
    with connection:
        connection.execute('DELETE FROM models')
        for path, (size, _) in inventory.items():
            if cancel.is_set():
                raise Cancelled
            workflows = direct[path] | ambiguous[path]
            status = STATUS_DIRECT if direct[path] else STATUS_AMBIGUOUS if ambiguous[path] else STATUS_UNUSED
            reason = t('comfy.reason.ambiguous_or_unused')
            if direct[path]:
                reason = t('comfy.reason.direct')
            if not workflow_count:
                status = STATUS_NO_WORKFLOWS
                reason = t('comfy.reason.no_workflows')
            connection.execute('INSERT INTO models VALUES (NULL,?,?,?,?,?,?,?,?)', (
                path, Path(path).name, status, size, len(workflows), '\n'.join(sorted(workflows)), newer.get(path), reason))
        for name, workflows in missing.items():
            connection.execute('INSERT INTO models VALUES (NULL,?,?,?,?,?,?,?,?)', (
                min(workflows), name, STATUS_MISSING, 0, len(workflows), '\n'.join(sorted(workflows)), None,
                t('comfy.reason.missing')))
    return len(inventory), workflow_count, len(missing), issues, examples
