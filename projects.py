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

from cleaners import extended, plain_path, unsafe

DAY = 86400
SKIP = {'.git', '.hg', '.svn', '$recycle.bin', 'system volume information', 'windows', 'program files',
        'program files (x86)', 'programdata', 'appdata', 'recovery', '.cache', 'site-packages',
        'steamapps', 'steamlibrary', 'epic games', 'xboxgames', 'windowsapps', 'riot games', '$windows.~bt',
        '.nuget', '.gradle', '.m2', '.cargo', '.rustup', '.vscode', '.cursor', 'go', 'scoop'}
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
    '__pycache__': ('Python', 'Python 位元組碼'),
    '.pytest_cache': ('Python', 'pytest 快取'),
    '.mypy_cache': ('Python', 'mypy 快取'),
    '.ruff_cache': ('Python', 'Ruff 快取'),
    '.tox': ('Python', 'tox 環境'),
    '.nox': ('Python', 'nox 環境'),
    '.hypothesis': ('Python', 'Hypothesis 資料'),
    '.ipynb_checkpoints': ('Jupyter', '筆記本自動備份'),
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
        stack, label = ALWAYS[lower]
        return stack, label, '自動重新產生', False
    if 'package.json' in names:
        if lower == 'node_modules':
            return 'Node.js', '依賴套件', 'npm install / pnpm install', True
        frameworks = {'.next': 'Next.js 建置', '.nuxt': 'Nuxt 建置', '.svelte-kit': 'SvelteKit 建置',
                      '.turbo': 'Turborepo 快取', '.parcel-cache': 'Parcel 快取', '.angular': 'Angular 快取',
                      '.docusaurus': 'Docusaurus 建置', '.expo': 'Expo 快取', '.vercel': 'Vercel 輸出'}
        if lower in frameworks:
            return 'Node.js', frameworks[lower], 'npm run build / dev', False
    if lower == 'target' and 'cargo.toml' in names:
        return 'Rust', 'Cargo 建置輸出', 'cargo build', False
    if lower == 'target' and 'pom.xml' in names:
        return 'Java', 'Maven 建置輸出', 'mvn package', False
    if lower in ('bin', 'obj') and has_ext(names, '.csproj', '.fsproj', '.vbproj'):
        return '.NET', f'{name} 建置輸出', 'dotnet build', False
    if lower == '.vs' and has_ext(names, '.sln', '.slnx'):
        return 'Visual Studio', 'IntelliSense 與使用者狀態', '開啟方案時重建', False
    if lower in ('x64', 'x86', 'arm64', 'debug', 'release') and has_ext(names, '.vcxproj', '.sln'):
        return 'C++', f'{name} 建置輸出', 'MSBuild 重新建置', False
    if lower in ('.venv', 'venv', 'env', '.env') and os.path.isfile(os.path.join(folder, name, 'pyvenv.cfg')):
        return 'Python', '虛擬環境', 'pip install -r / uv sync', True
    if lower.startswith('cmake-build-') and 'cmakelists.txt' in names:
        return 'C++', 'CLion CMake 建置', '重新設定 CMake', False
    if lower == 'build':
        if 'cmakelists.txt' in names and os.path.isfile(os.path.join(folder, name, 'CMakeCache.txt')):
            return 'C++', 'CMake 建置', '重新設定 CMake', False
        if {'build.gradle', 'build.gradle.kts'} & names:
            return 'Gradle', 'Gradle 建置輸出', 'gradle build', False
        if 'pubspec.yaml' in names:
            return 'Flutter', 'Flutter 建置輸出', 'flutter build', False
    if lower == '.gradle' and {'build.gradle', 'build.gradle.kts', 'settings.gradle', 'settings.gradle.kts'} & names:
        return 'Gradle', '專案 Gradle 快取', 'gradle build', False
    if lower == '.dart_tool' and 'pubspec.yaml' in names:
        return 'Flutter', 'Dart 工具快取', 'flutter pub get', False
    if lower == '.terraform' and has_ext(names, '.tf'):
        return 'Terraform', 'Provider 與模組', 'terraform init', True
    if lower == 'vendor' and 'composer.json' in names and 'go.mod' not in names:
        return 'PHP', 'Composer 依賴', 'composer install', True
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


def find(root, cancel, found, progress, excluded=()):
    """Walk root and call found(Artifact) for each build artifact."""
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
    if not still_artifact(path):
        errors.append(f'{path} · 已不符合建置產物條件，未刪除')
        return False

    def retry(function, target, _):
        try:
            os.chmod(target, stat.S_IWRITE)
            function(target)
        except OSError as error:
            errors.append(f'{plain_path(target)} · {error.strerror or error}')

    shutil.rmtree(extended(path), onexc=retry)
    return not os.path.lexists(extended(path))
