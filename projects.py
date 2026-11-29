"""Find rebuildable build outputs and dependency folders inside code projects.

An artifact is reported only when the project marker next to it proves what it
is, for example node_modules beside package.json or target beside Cargo.toml.
"""

import os
import shutil
import stat
import time
from dataclasses import dataclass
from pathlib import Path

import native_scanner
from cleaners import extended, plain_path, unsafe
from i18n import t

DAY = 86400
SKIP = {'.git', '.hg', '.svn', '$recycle.bin', 'system volume information', 'windows', 'program files',
        'program files (x86)', 'programdata', 'appdata', 'recovery', '.cache', 'site-packages',
        'steamapps', 'steamlibrary', 'epic games', 'xboxgames', 'windowsapps', 'riot games', '$windows.~bt',
        '.nuget', '.gradle', '.m2', '.cargo', '.rustup', '.vscode', '.cursor', 'go', 'scoop',
        # Package managers' own stores: their packages ship package.json and node_modules, but they are not
        # the user's projects, and the manager rewrites them behind our back (bun renames its cache entries).
        '.bun', '.npm', '.pnpm-store', '.yarn', '.deno', '.pub-cache', '.nvm', '.volta', 'node_modules'}
CODE_FOLDERS = ('dev', 'code', 'src', 'source', 'repos', 'projects', 'project', 'git', 'github', 'gitlab',
                'work', 'workspace', 'workspaces', 'sandbox', 'apps', 'web')


def outermost(paths):
    """Drop folders already covered by another folder in the list."""
    normalized = sorted({os.path.normcase(os.path.abspath(path)): os.path.abspath(path) for path in paths}.items(),
                        key=lambda pair: len(pair[0]))
    kept = []
    for key, path in normalized:
        if not any(key == other or key.startswith(other.rstrip(os.sep) + os.sep) for other, _ in kept):
            kept.append((key, path))
    return [path for _, path in kept]


def auto_roots(drives):
    """The whole user folder plus common code folders at the top of every fixed drive."""
    roots = [str(Path.home())]
    for drive in drives:
        try:
            names = {entry.name.lower(): entry.path for entry in os.scandir(drive) if entry.is_dir(follow_symlinks=False)}
        except OSError:
            continue
        roots += [path for name, path in names.items() if name in CODE_FOLDERS]
    return outermost(roots)
ALWAYS = {
    '__pycache__': ('Python', 'projects.label.pycache'),
    '.pytest_cache': ('Python', 'projects.label.pytest'),
    '.mypy_cache': ('Python', 'projects.label.mypy'),
    '.ruff_cache': ('Python', 'projects.label.ruff'),
    '.tox': ('Python', 'projects.label.tox'),
    '.nox': ('Python', 'projects.label.nox'),
    '.hypothesis': ('Python', 'projects.label.hypothesis'),
    '.ipynb_checkpoints': ('Jupyter', 'projects.label.ipynb'),
}


@dataclass
class Artifact:
    path: str
    project: str
    stack: str
    label: str
    size: int
    files: int
    idle_days: int
    rebuild: str
    heavy: bool  # True when rebuilding costs a reinstall rather than a quick build.


def has_ext(names, *suffixes):
    return any(name.endswith(suffixes) for name in names)


def match(name, folder, names):
    """Return (stack, label, rebuild command, heavy) or None for a child folder."""
    lower = name.lower()
    if lower in ALWAYS:
        stack, label_key = ALWAYS[lower]
        return stack, t(label_key), t('projects.rebuild.auto'), False
    if 'package.json' in names:
        if lower == 'node_modules':
            return 'Node.js', t('projects.label.node_modules'), 'npm install / pnpm install', True
        frameworks = {'.next': 'projects.label.next', '.nuxt': 'projects.label.nuxt', '.svelte-kit': 'projects.label.svelte',
                      '.turbo': 'projects.label.turbo', '.parcel-cache': 'projects.label.parcel', '.angular': 'projects.label.angular',
                      '.docusaurus': 'projects.label.docusaurus', '.expo': 'projects.label.expo', '.vercel': 'projects.label.vercel'}
        if lower in frameworks:
            return 'Node.js', t(frameworks[lower]), 'npm run build / dev', False
    if lower == 'target' and 'cargo.toml' in names:
        return 'Rust', t('projects.label.cargo'), 'cargo build', False
    if lower == 'target' and 'pom.xml' in names:
        return 'Java', t('projects.label.maven'), 'mvn package', False
    if lower in ('bin', 'obj') and has_ext(names, '.csproj', '.fsproj', '.vbproj'):
        return '.NET', t('projects.label.named_build', name=name), 'dotnet build', False
    if lower == '.vs' and has_ext(names, '.sln', '.slnx'):
        return 'Visual Studio', t('projects.label.vs'), t('projects.rebuild.vs_open'), False
    if lower in ('x64', 'x86', 'arm64', 'debug', 'release') and has_ext(names, '.vcxproj', '.sln'):
        return 'C++', t('projects.label.named_build', name=name), t('projects.rebuild.msbuild'), False
    if lower in ('.venv', 'venv', 'env', '.env') and os.path.isfile(os.path.join(folder, name, 'pyvenv.cfg')):
        return 'Python', t('projects.label.venv'), 'pip install -r / uv sync', True
    if lower.startswith('cmake-build-') and 'cmakelists.txt' in names:
        return 'C++', t('projects.label.clion_cmake'), t('projects.rebuild.cmake'), False
    if lower == 'build':
        if 'cmakelists.txt' in names and os.path.isfile(os.path.join(folder, name, 'CMakeCache.txt')):
            return 'C++', t('projects.label.cmake'), t('projects.rebuild.cmake'), False
        if {'build.gradle', 'build.gradle.kts'} & names:
            return 'Gradle', t('projects.label.gradle_build'), 'gradle build', False
        if 'pubspec.yaml' in names:
            return 'Flutter', t('projects.label.flutter_build'), 'flutter build', False
    if lower == '.gradle' and {'build.gradle', 'build.gradle.kts', 'settings.gradle', 'settings.gradle.kts'} & names:
        return 'Gradle', t('projects.label.gradle_cache'), 'gradle build', False
    if lower == '.dart_tool' and 'pubspec.yaml' in names:
        return 'Flutter', t('projects.label.dart_tool'), 'flutter pub get', False
    if lower == '.terraform' and has_ext(names, '.tf'):
        return 'Terraform', t('projects.label.terraform'), 'terraform init', True
    if lower == 'vendor' and 'composer.json' in names and 'go.mod' not in names:
        return 'PHP', t('projects.label.composer'), 'composer install', True
    return None


def folder_size(path, cancel):
    size = files = 0
    stack = [extended(path)]
    while stack and not cancel.is_set():
        try:
            with os.scandir(stack.pop()) as entries:
                for entry in entries:
                    try:
                        meta = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if unsafe(meta):
                        continue  # pnpm and workspace links point at data that lives elsewhere.
                    if stat.S_ISDIR(meta.st_mode):
                        stack.append(entry.path)
                    else:
                        size += meta.st_size
                        files += 1
        except OSError:
            continue
    return size, files


def _find_python(root, cancel, found, progress, excluded=()):
    """Walk root in Python and call found(Artifact) for each build artifact."""
    now = time.time()
    excluded = {os.path.normcase(os.path.abspath(path)) for path in excluded}
    stack = [os.path.abspath(root)]
    visited = 0
    while stack and not cancel.is_set():
        folder = stack.pop()
        visited += 1
        if visited % 200 == 0:
            progress(folder)
        try:
            with os.scandir(extended(folder)) as entries:
                listing = []
                for entry in entries:
                    try:
                        listing.append((entry, entry.stat(follow_symlinks=False)))
                    except OSError:
                        continue
        except OSError:
            continue
        names = {entry.name.lower() for entry, _ in listing}
        artifacts = []
        latest = 0
        for entry, meta in listing:
            if unsafe(meta):
                continue
            if not stat.S_ISDIR(meta.st_mode):
                latest = max(latest, meta.st_mtime)
                continue
            path = os.path.join(folder, entry.name)
            if os.path.normcase(path) in excluded:
                continue
            kind = match(entry.name, folder, names)
            if kind:
                artifacts.append((path, kind))
            else:
                latest = max(latest, meta.st_mtime)
                if entry.name.lower() not in SKIP:
                    stack.append(path)
        for path, (stack_name, label, rebuild, heavy) in artifacts:
            if cancel.is_set():
                return
            progress(path)
            size, files = folder_size(path, cancel)
            idle = int((now - latest) // DAY) if latest else 0
            found(Artifact(path, folder, stack_name, label, size, files, max(0, idle), rebuild, heavy))


def _artifact_from_rust(ev):
    label = t(ev['label_key'], name=ev['name']) if ev.get('label_named') else t(ev['label_key'])
    rebuild = t(ev['rebuild']) if ev.get('rebuild_is_key') else ev['rebuild']
    return Artifact(
        path=ev['path'],
        project=ev['project'],
        stack=ev['stack'],
        label=label,
        size=int(ev['size']),
        files=int(ev['files']),
        idle_days=int(ev['idle_days']),
        rebuild=rebuild,
        heavy=bool(ev['heavy']),
    )


def find_many(roots, cancel, found, progress, excluded=(), *, force_python=False):
    """Walk all project roots (in parallel native Rust when available) and call found(Artifact)."""
    roots = [os.path.abspath(str(r)) for r in roots if not cancel.is_set()]
    if not roots or cancel.is_set():
        return
    if not force_python and native_scanner.find_binary() is not None:
        ok = native_scanner.run_scan_projects(
            roots,
            excluded,
            cancel,
            on_artifact=lambda ev: found(_artifact_from_rust(ev)),
            on_progress=progress,
        )
        if ok:
            return
    for root in roots:
        if cancel.is_set():
            return
        _find_python(root, cancel, found, progress, excluded)


def find(root, cancel, found, progress, excluded=(), *, force_python=False):
    """Walk root and call found(Artifact) for each build artifact."""
    if force_python:
        _find_python(root, cancel, found, progress, excluded)
    else:
        find_many([root], cancel, found, progress, excluded, force_python=False)


def still_artifact(path):
    folder, name = os.path.split(os.path.abspath(path))
    try:
        meta = os.lstat(extended(path))
        names = {entry.name.lower() for entry in os.scandir(extended(folder))}
    except OSError:
        return False
    return stat.S_ISDIR(meta.st_mode) and not unsafe(meta) and match(name, folder, names) is not None


def delete(path, errors):
    """Permanently delete a verified artifact folder. Links inside are removed, never followed."""
    if not os.path.lexists(extended(path)):
        errors.append(t('projects.err_gone', path=path))
        return False
    if not still_artifact(path):
        errors.append(t('projects.err_not_artifact', path=path))
        return False

    def retry(function, target, _):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError as error:
            errors.append(f'{plain_path(target)} · {error.strerror or error}')

    shutil.rmtree(extended(path), onexc=retry)
    return not os.path.lexists(extended(path))
