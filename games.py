"""Installed PC game discovery across major launchers and standalone installs."""

import json
import os
import re
import stat
import winreg
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path

import engine
import verdict
from cleaners import unsafe
from i18n import t
from projects import folder_size

PLATFORMS = ('steam', 'hoyoplay', 'epic', 'xbox', 'riot', 'gog', 'ea', 'ubisoft', 'battlenet', 'standalone')
PLATFORM_NAMES = {
    'steam': 'Steam',
    'hoyoplay': 'HoYoPlay',
    'epic': 'Epic Games',
    'xbox': 'Xbox',
    'riot': 'Riot Games',
    'gog': 'GOG',
    'ea': 'EA',
    'ubisoft': 'Ubisoft',
    'battlenet': 'Battle.net',
}

MIN_MANIFEST_SIZE = 10 * 1024 ** 2
MIN_GAME_SIZE = 100 * 1024 ** 2

_KV_RE = re.compile(r'"([^"\\]*(?:\\.[^"\\]*)*)"\s+"([^"\\]*(?:\\.[^"\\]*)*)"')
_LAUNCHER_ROOT_NAMES = frozenset((
    'steam', 'steamlibrary', 'steamapps', 'epic games', 'hoyoplay', 'mihoyo launcher',
    'ubisoft game launcher', 'gog galaxy', 'riot games', 'xboxgames', 'ea games',
    'origin games', 'battle.net', 'kuro games', 'gryphlink', 'gryphline', 'hypergryph',
))
_SKIP_SCAN_NAMES = _LAUNCHER_ROOT_NAMES | frozenset((
    'windows', 'users', 'programdata', 'program files (x86)', '$recycle.bin',
    'system volume information', 'recovery', 'perflogs', 'msocache', 'intel', 'amd',
    'nvidia', 'onedrive', 'temp', 'tmp', 'downloads', 'documents', 'pictures', 'videos',
    'comfyui', 'ollama', 'stabilitymatrix', 'hugging_face', 'hf_home', 'hf_cache',
))


@dataclass
class Game:
    platform: str
    name: str
    drive: str
    size: int
    mtime: float
    path: str
    appid: str = ''
    launcher_path: str = ''

    def to_json(self):
        return asdict(self)


def platform_label(code):
    if code == 'standalone':
        return t('games.platform_standalone')
    return PLATFORM_NAMES.get(code, code)


def move_tip(platform):
    if platform in ('steam', 'hoyoplay', 'epic', 'xbox', 'riot', 'standalone'):
        return t(f'games.tip.{platform}')
    return t('games.tip.other_launcher')


def drive_of(path):
    drive, _ = os.path.splitdrive(os.path.abspath(path))
    return (drive.upper() + '\\') if drive else ''


def _newest(path):
    latest = 0.0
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


def _is_covered(path, covered):
    norm = verdict.normal(path)
    return any(verdict.within(norm, item) or verdict.within(item, norm) for item in covered)


def _is_launcher_root(path):
    norm = verdict.normal(path).rstrip(os.sep)
    if os.path.basename(norm) in _LAUNCHER_ROOT_NAMES:
        return True
    return os.path.isdir(os.path.join(path, 'steamapps')) or os.path.isdir(os.path.join(path, 'games'))


def _sub_dirs(folder):
    items = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    meta = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not unsafe(meta) and stat.S_ISDIR(meta.st_mode):
                    items.append((entry.name.lower(), entry.path))
    except OSError:
        pass
    return items


def _looks_like_game_dir(path):
    base = os.path.basename(os.path.normpath(path)).lower()
    if base in verdict.STANDALONE_GAMES:
        return True
    for name, sub in _sub_dirs(path):
        if name in ('wuthering waves game', 'windowsnoeditor'):
            return True
        if name.endswith('_data') and not name.startswith(verdict._NON_GAME_DATA_PREFIXES):
            for sub_name, _ in _sub_dirs(sub):
                if sub_name in ('streamingassets', 'persistent', 'il2cpp_data', 'assetbundles'):
                    return True
        if name == 'content':
            for sub_name, _ in _sub_dirs(sub):
                if sub_name in ('paks', 'patchpaks', 'tagpatchpaks'):
                    return True
        if name in ('client', 'game') or name in verdict.STANDALONE_GAMES:
            if (os.path.isdir(os.path.join(sub, 'WindowsNoEditor'))
                    or os.path.isdir(os.path.join(sub, 'Content', 'Paks'))
                    or os.path.isdir(os.path.join(sub, 'Saved', 'Resources'))):
                return True
            for sub_name, sub2 in _sub_dirs(sub):
                if sub_name.endswith('_data') and not sub_name.startswith(verdict._NON_GAME_DATA_PREFIXES):
                    for s3, _ in _sub_dirs(sub2):
                        if s3 in ('streamingassets', 'persistent', 'il2cpp_data', 'assetbundles'):
                            return True
        else:
            if os.path.isdir(os.path.join(sub, 'Content', 'Paks')):
                return True
    return False


def _vdf_paths(text):
    paths = []
    for key, val in _KV_RE.findall(text):
        if key.lower() == 'path':
            paths.append(val.replace('\\\\', '\\'))
    return paths


def _acf_fields(text):
    fields = {}
    for key, val in _KV_RE.findall(text):
        k = key.lower()
        if k not in fields:
            fields[k] = val.replace('\\\\', '\\')
    return fields


def _record(game, found, covered):
    norm = verdict.normal(game.path)
    if any(verdict.within(norm, c) or verdict.within(c, norm) for c in covered):
        return
    covered.append(norm)
    found.append(game)


def _measure_sizes(paths, drives, cancel):
    """Measure unique candidate folder sizes in parallel, tuning workers to HDD/SSD."""
    unique = []
    seen = set()
    for path in paths:
        norm = verdict.normal(path)
        if norm not in seen:
            seen.add(norm)
            unique.append((norm, path))
    if not unique:
        return {}
    sample_root = drives[0] if drives else unique[0][1]
    workers = min(4, max(2, engine.scan_worker_count(sample_root))) if len(unique) > 1 else 1
    results = {}
    if workers <= 1:
        for norm, path in unique:
            if cancel.is_set():
                break
            results[norm] = folder_size(path, cancel)[0]
        return results
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(folder_size, path, cancel): norm for norm, path in unique}
        for future, norm in futures.items():
            if cancel.is_set():
                break
            try:
                results[norm] = future.result()[0]
            except OSError:
                results[norm] = 0
    return results


def steam(drives, cancel, found, covered):
    steam_dirs = []
    for hive, sub, value in (
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Valve\Steam', 'InstallPath'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Valve\Steam', 'InstallPath'),
        (winreg.HKEY_CURRENT_USER, r'Software\Valve\Steam', 'SteamPath'),
    ):
        try:
            with winreg.OpenKey(hive, sub) as key:
                val = str(winreg.QueryValueEx(key, value)[0])
                if os.path.isdir(val):
                    steam_dirs.append(os.path.abspath(val))
        except OSError:
            pass
    for drive in drives:
        candidate = os.path.join(drive, 'Program Files (x86)', 'Steam')
        if os.path.isdir(candidate):
            steam_dirs.append(candidate)

    steam_exe = ''
    libraries = []
    seen_libs = set()

    def add_lib(path):
        if not path:
            return
        norm = verdict.normal(path)
        if norm not in seen_libs and os.path.isdir(os.path.join(path, 'steamapps')):
            seen_libs.add(norm)
            libraries.append(os.path.abspath(path))

    for sdir in steam_dirs:
        exe = os.path.join(sdir, 'steam.exe')
        if not steam_exe and os.path.isfile(exe):
            steam_exe = exe
        add_lib(sdir)
        vdf = os.path.join(sdir, 'steamapps', 'libraryfolders.vdf')
        if os.path.isfile(vdf):
            try:
                for lib_path in _vdf_paths(Path(vdf).read_text(encoding='utf-8', errors='replace')):
                    add_lib(lib_path)
            except OSError:
                pass
    for drive in drives:
        add_lib(os.path.join(drive, 'SteamLibrary'))

    candidates = []
    need_measure = []
    for lib in libraries:
        apps_dir = os.path.join(lib, 'steamapps')
        try:
            acfs = sorted(Path(apps_dir).glob('appmanifest_*.acf'))
        except OSError:
            continue
        for acf in acfs:
            if cancel.is_set():
                return
            try:
                fields = _acf_fields(acf.read_text(encoding='utf-8', errors='replace'))
            except OSError:
                continue
            appid = fields.get('appid', '')
            if appid == '228980':  # Steamworks Common Redistributables
                continue
            installdir = fields.get('installdir', '')
            if not installdir:
                continue
            game_dir = os.path.join(apps_dir, 'common', installdir)
            if not os.path.isdir(game_dir) or _is_covered(game_dir, covered):
                continue
            try:
                manifest_size = int(fields.get('sizeondisk') or 0)
            except ValueError:
                manifest_size = 0
            if manifest_size < MIN_MANIFEST_SIZE:
                need_measure.append(game_dir)
            candidates.append((game_dir, appid, fields, installdir, manifest_size))

    measured = _measure_sizes(need_measure, drives, cancel)
    for game_dir, appid, fields, installdir, manifest_size in candidates:
        if cancel.is_set():
            return
        if _is_covered(game_dir, covered):
            continue
        size = manifest_size if manifest_size >= MIN_MANIFEST_SIZE else measured.get(verdict.normal(game_dir), 0)
        if size < MIN_MANIFEST_SIZE:
            continue
        try:
            mtime = max(
                float(fields.get('lastplayed') or 0),
                float(fields.get('lastupdated') or 0),
                _newest(game_dir),
            )
        except ValueError:
            mtime = _newest(game_dir)
        name = fields.get('name') or installdir
        _record(
            Game('steam', name, drive_of(game_dir), size, mtime, game_dir, appid=appid, launcher_path=steam_exe),
            found,
            covered,
        )


def hoyoplay(drives, cancel, found, covered):
    launcher_roots = []
    candidates = []
    for reg_root in (r'Software\Cognosphere\HYP', r'Software\miHoYo\HYP'):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, reg_root) as root_key:
                ver_idx = 0
                while True:
                    if cancel.is_set():
                        return
                    try:
                        ver_name = winreg.EnumKey(root_key, ver_idx)
                        ver_idx += 1
                    except OSError:
                        break
                    with winreg.OpenKey(root_key, ver_name) as ver_key:
                        try:
                            lpath = str(winreg.QueryValueEx(ver_key, 'InstallPath')[0])
                        except OSError:
                            lpath = ''
                        lexe = os.path.join(lpath, 'launcher.exe') if lpath else ''
                        launcher = lexe if os.path.isfile(lexe) else lpath
                        if lpath and os.path.isdir(lpath):
                            launcher_roots.append((lpath, launcher))
                        g_idx = 0
                        while True:
                            try:
                                game_key_name = winreg.EnumKey(ver_key, g_idx)
                                g_idx += 1
                            except OSError:
                                break
                            with winreg.OpenKey(ver_key, game_key_name) as game_key:
                                try:
                                    install_path = str(winreg.QueryValueEx(game_key, 'GameInstallPath')[0])
                                except OSError:
                                    continue
                                if not install_path or not os.path.isdir(install_path) or _is_covered(install_path, covered):
                                    continue
                                try:
                                    biz = str(winreg.QueryValueEx(game_key, 'GameBiz')[0])
                                except OSError:
                                    biz = game_key_name
                                abs_path = os.path.abspath(install_path)
                                candidates.append((abs_path, biz, launcher, MIN_MANIFEST_SIZE))
        except OSError:
            pass

    for drive in drives:
        for rel in (
            os.path.join('Program Files', 'HoYoPlay'),
            'HoYoPlay',
            os.path.join('Program Files', 'miHoYo Launcher'),
            'miHoYo Launcher',
        ):
            base = os.path.join(drive, rel)
            if os.path.isdir(base):
                lexe = os.path.join(base, 'launcher.exe')
                launcher_roots.append((base, lexe if os.path.isfile(lexe) else base))

    for base, launcher in launcher_roots:
        games_dir = os.path.join(base, 'games')
        for name, sub in _sub_dirs(games_dir):
            if cancel.is_set():
                return
            if not _is_covered(sub, covered):
                candidates.append((sub, '', launcher, MIN_GAME_SIZE))

    sizes = _measure_sizes([c[0] for c in candidates], drives, cancel)
    for path, biz, launcher, min_size in candidates:
        if cancel.is_set():
            return
        if _is_covered(path, covered):
            continue
        size = sizes.get(verdict.normal(path), 0)
        if size >= min_size:
            _record(
                Game(
                    'hoyoplay',
                    os.path.basename(os.path.normpath(path)),
                    drive_of(path),
                    size,
                    _newest(path),
                    path,
                    appid=biz,
                    launcher_path=launcher,
                ),
                found,
                covered,
            )


def epic(cancel, found, covered):
    manifest_dirs = []
    progdata = os.environ.get('PROGRAMDATA', r'C:\ProgramData')
    manifest_dirs.append(os.path.join(progdata, 'Epic', 'EpicGamesLauncher', 'Data', 'Manifests'))
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Epic Games\EpicGamesLauncher') as key:
            appdata_path = str(winreg.QueryValueEx(key, 'AppDataPath')[0])
            manifest_dirs.append(os.path.join(appdata_path, 'Manifests'))
    except OSError:
        pass

    seen_files = set()
    candidates = []
    for mdir in manifest_dirs:
        if not os.path.isdir(mdir):
            continue
        try:
            items = sorted(Path(mdir).glob('*.item'))
        except OSError:
            continue
        for item in items:
            if cancel.is_set():
                return
            key = verdict.normal(str(item))
            if key in seen_files:
                continue
            seen_files.add(key)
            try:
                data = json.loads(item.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            loc = data.get('InstallLocation') or ''
            if not loc or not os.path.isdir(loc) or _is_covered(loc, covered):
                continue
            candidates.append((os.path.abspath(loc), data))

    sizes = _measure_sizes([loc for loc, _ in candidates], [], cancel)
    for loc, data in candidates:
        if cancel.is_set():
            return
        if _is_covered(loc, covered):
            continue
        size = sizes.get(verdict.normal(loc), 0)
        if size <= 0:
            try:
                size = int(data.get('InstallSize') or 0)
            except (TypeError, ValueError):
                size = 0
        if size < MIN_MANIFEST_SIZE:
            continue
        name = data.get('DisplayName') or os.path.basename(os.path.normpath(loc))
        _record(
            Game(
                'epic',
                name,
                drive_of(loc),
                size,
                _newest(loc),
                loc,
                appid=str(data.get('AppName') or ''),
            ),
            found,
            covered,
        )


def other_launchers(drives, cancel, found, covered):
    patterns = (
        ('xbox', ('XboxGames',)),
        ('riot', ('Riot Games',)),
        ('gog', (os.path.join('GOG Galaxy', 'Games'), os.path.join('Program Files (x86)', 'GOG Galaxy', 'Games'))),
        ('ea', ('EA Games', 'Origin Games', os.path.join('Program Files', 'EA Games'))),
        ('ubisoft', (os.path.join('Ubisoft', 'Ubisoft Game Launcher', 'games'),
                     os.path.join('Program Files (x86)', 'Ubisoft', 'Ubisoft Game Launcher', 'games'))),
        ('battlenet', (os.path.join('Battle.net', 'Games'), os.path.join('Program Files (x86)', 'Battle.net', 'Games'))),
    )
    candidates = []
    for drive in drives:
        for platform, rels in patterns:
            for rel in rels:
                root = os.path.join(drive, rel)
                if not os.path.isdir(root):
                    continue
                for low_name, sub in _sub_dirs(root):
                    if cancel.is_set():
                        return
                    if platform == 'riot' and low_name == 'riot client':
                        continue
                    if not _is_covered(sub, covered):
                        candidates.append((sub, platform))

    sizes = _measure_sizes([sub for sub, _ in candidates], drives, cancel)
    for sub, platform in candidates:
        if cancel.is_set():
            return
        if _is_covered(sub, covered):
            continue
        size = sizes.get(verdict.normal(sub), 0)
        if size >= MIN_GAME_SIZE:
            _record(
                Game(platform, os.path.basename(sub), drive_of(sub), size, _newest(sub), sub),
                found,
                covered,
            )


def standalone(drives, cancel, found, covered):
    windir = verdict.normal(os.environ.get('WINDIR', r'C:\Windows'))
    appdata = verdict.normal(str(Path.home() / 'AppData'))
    progdata = verdict.normal(os.environ.get('ProgramData', r'C:\ProgramData'))

    candidates = []

    # Pass A: Windows Uninstall registry entries with an InstallLocation pointing to a standalone game directory.
    for hive, subkey in (
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall'),
        (winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall'),
        (winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Uninstall'),
    ):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                idx = 0
                while True:
                    if cancel.is_set():
                        return
                    try:
                        entry_name = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    try:
                        with winreg.OpenKey(key, entry_name) as item:
                            display_name = str(winreg.QueryValueEx(item, 'DisplayName')[0]).strip()
                            install_loc = str(winreg.QueryValueEx(item, 'InstallLocation')[0]).strip().strip('"')
                    except OSError:
                        continue
                    if not display_name or not install_loc or not os.path.isdir(install_loc):
                        continue
                    norm = verdict.normal(install_loc)
                    if verdict.within(norm, windir) or verdict.within(norm, appdata) or verdict.within(norm, progdata):
                        continue
                    if _is_launcher_root(install_loc) or _is_covered(install_loc, covered):
                        continue
                    if _looks_like_game_dir(install_loc):
                        candidates.append((os.path.abspath(install_loc), display_name))
        except OSError:
            pass

    # Pass B: Shallow fixed-drive scan for portable / un-registered standalone installs.
    for drive in drives:
        containers = [drive] + [
            os.path.join(drive, name) for name in ('Games', 'Game', 'Program Files')
            if os.path.isdir(os.path.join(drive, name))
        ]
        for container in containers:
            for low_name, sub in _sub_dirs(container):
                if cancel.is_set():
                    return
                if low_name in _SKIP_SCAN_NAMES or low_name.startswith(('$', '.')):
                    continue
                if _is_launcher_root(sub) or _is_covered(sub, covered):
                    continue
                if _looks_like_game_dir(sub):
                    candidates.append((sub, os.path.basename(sub)))

    sizes = _measure_sizes([loc for loc, _ in candidates], drives, cancel)
    for loc, display_name in candidates:
        if cancel.is_set():
            return
        if _is_covered(loc, covered):
            continue
        size = sizes.get(verdict.normal(loc), 0)
        if size >= MIN_GAME_SIZE:
            _record(
                Game('standalone', display_name, drive_of(loc), size, _newest(loc), loc),
                found,
                covered,
            )


def find(drives, cancel, emit, progress):
    """Discover installed PC games across launchers and standalone installs, sorted by size descending."""
    found = []
    covered = []
    steps = (
        ('Steam', lambda: steam(drives, cancel, found, covered)),
        ('HoYoPlay', lambda: hoyoplay(drives, cancel, found, covered)),
        ('Epic Games', lambda: epic(cancel, found, covered)),
        ('Xbox / Riot / GOG / EA / Ubisoft', lambda: other_launchers(drives, cancel, found, covered)),
        (t('games.platform_standalone'), lambda: standalone(drives, cancel, found, covered)),
    )
    for label, step in steps:
        if cancel.is_set():
            break
        progress(t('games.searching', label=label))
        step()
    found.sort(key=lambda game: game.size, reverse=True)
    for game in found:
        emit(game)
    return found
