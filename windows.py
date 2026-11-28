"""Windows drive discovery, Explorer integration and Recycle Bin operations."""

import ctypes as ct
import os
import subprocess
import uuid
from ctypes import wintypes as wt

from i18n import t


def ui_language():
    """Return the user's Windows UI display language as a BCP-47 tag (e.g. 'zh-TW', 'en-US')."""
    try:
        kernel = ct.windll.kernel32
        lang_id = kernel.GetUserDefaultUILanguage()
        buffer = ct.create_unicode_buffer(85)
        if kernel.LCIDToLocaleName(wt.DWORD(lang_id), buffer, len(buffer), 0) > 0 and buffer.value:
            return buffer.value
    except (AttributeError, OSError):
        pass
    try:
        buffer = ct.create_unicode_buffer(85)
        if ct.windll.kernel32.GetUserDefaultLocaleName(buffer, len(buffer)) > 0 and buffer.value:
            return buffer.value
    except (AttributeError, OSError):
        pass
    return None


def enable_dpi_awareness():
    """Keep Tk 8.6 at one native DPI throughout the process."""
    user = ct.windll.user32
    try:
        set_awareness = user.SetProcessDpiAwarenessContext
    except AttributeError:
        user.SetProcessDPIAware()
    else:
        set_awareness.argtypes = (ct.c_void_p,)
        set_awareness.restype = wt.BOOL
        set_awareness(ct.c_void_p(-2))  # DPI_AWARENESS_CONTEXT_SYSTEM_AWARE


def system_dpi():
    try:
        return ct.windll.user32.GetDpiForSystem() or 96
    except AttributeError:
        return 96


def work_area():
    area = wt.RECT()
    if ct.windll.user32.SystemParametersInfoW(0x0030, 0, ct.byref(area), 0):  # SPI_GETWORKAREA
        return area.left, area.top, area.right, area.bottom
    return None


def drives():
    kernel = ct.windll.kernel32
    mask = kernel.GetLogicalDrives()
    return [(root, kind == 3) for index in range(26) if mask & (1 << index)
            for root in [f'{chr(65 + index)}:\\']
            for kind in [kernel.GetDriveTypeW(ct.c_wchar_p(root))] if kind in (2, 3)]


def volume_root(path):
    buffer = ct.create_unicode_buffer(32768)
    if ct.windll.kernel32.GetVolumePathNameW(ct.c_wchar_p(os.path.abspath(path)), buffer, len(buffer)):
        return buffer.value
    return None


def volume_label(root):
    """Return the volume label of a drive root (e.g. 'Windows'), or '' if none/unreadable."""
    try:
        name_buf = ct.create_unicode_buffer(261)
        if ct.windll.kernel32.GetVolumeInformationW(
            ct.c_wchar_p(root), name_buf, len(name_buf), None, None, None, None, 0
        ):
            return name_buf.value.strip()
    except (AttributeError, OSError):
        pass
    return ''


def downloads_folder():
    """The user's real Downloads folder, which may have been moved to another drive."""
    try:
        pointer = ct.c_wchar_p()
        folder_id = guid('374de290-123f-4565-9164-39c4925e467b')  # FOLDERID_Downloads
        if ct.windll.shell32.SHGetKnownFolderPath(ct.byref(folder_id), 0, None, ct.byref(pointer)) == 0:
            path = pointer.value
            ct.windll.ole32.CoTaskMemFree(pointer)
            return path
    except (AttributeError, OSError):
        pass
    return os.path.join(os.path.expanduser('~'), 'Downloads')


def download_folders():
    """(folder, source) for Windows Downloads and any custom browser download folder."""
    import json
    import re
    found = [(downloads_folder(), t('windows.downloads_label'))]
    local = os.environ.get('LOCALAPPDATA', '')
    roaming = os.environ.get('APPDATA', '')
    chromium = (('Google', 'Chrome'), ('Microsoft', 'Edge'), ('BraveSoftware', 'Brave-Browser'), ('Vivaldi',))
    for parts in chromium:
        user_data = os.path.join(local, *parts, 'User Data')
        try:
            profiles = [entry.path for entry in os.scandir(user_data) if entry.is_dir()]
        except OSError:
            continue
        for profile in profiles:
            try:
                with open(os.path.join(profile, 'Preferences'), encoding='utf-8') as stream:
                    preferences = json.load(stream)
            except (OSError, ValueError):
                continue
            for section in ('download', 'savefile'):
                folder = (preferences.get(section) or {}).get('default_directory')
                if folder:
                    found.append((folder, parts[-1].replace('-Browser', '')))
    firefox = os.path.join(roaming, 'Mozilla', 'Firefox', 'Profiles')
    try:
        profiles = [entry.path for entry in os.scandir(firefox) if entry.is_dir()]
    except OSError:
        profiles = []
    for profile in profiles:
        try:
            text = open(os.path.join(profile, 'prefs.js'), encoding='utf-8', errors='replace').read()
        except OSError:
            continue
        match = re.search(r'user_pref\("browser\.download\.dir",\s*"((?:[^"\\]|\\.)*)"\)', text)
        if match:
            found.append((match[1].encode().decode('unicode_escape'), 'Firefox'))
    result, seen = [], set()
    for folder, source in found:
        key = os.path.normcase(os.path.abspath(folder))
        if key not in seen and os.path.isdir(folder):
            seen.add(key)
            result.append((os.path.abspath(folder), source))
    return result


def reveal(path, directory=False):
    """Open a folder, or open the folder holding a file with that file selected."""
    if directory:
        os.startfile(path)
        return
    path = os.path.abspath(path)
    if not os.path.lexists(path):
        raise FileNotFoundError(2, os.strerror(2), path)
    # Ask the shell directly. Passing "/select,<path>" to explorer.exe breaks on paths with spaces:
    # the argument gets quoted as a whole, Explorer ignores it and opens its default folder instead.
    shell32 = ct.windll.shell32
    shell32.ILCreateFromPathW.restype = ct.c_void_p
    shell32.ILCreateFromPathW.argtypes = [ct.c_wchar_p]
    shell32.SHOpenFolderAndSelectItems.argtypes = [ct.c_void_p, ct.c_uint, ct.c_void_p, ct.c_ulong]
    shell32.ILFree.argtypes = [ct.c_void_p]
    item = shell32.ILCreateFromPathW(path)
    if item:
        try:
            ct.windll.ole32.CoInitialize(None)
            if shell32.SHOpenFolderAndSelectItems(item, 0, None, 0) == 0:
                return
        finally:
            shell32.ILFree(item)
    subprocess.Popen(f'explorer.exe /select,"{path}"')  # explorer parses its own command line


def method(pointer, index, *types):
    table = ct.cast(pointer, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
    return ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *types)(table[index])


def guid(value):
    return (ct.c_ubyte * 16).from_buffer_copy(uuid.UUID(value).bytes_le)


def check(code):
    if code < 0:
        raise OSError(t('windows.shell_error', code=code & 0xffffffff))


def on_disk(path):
    """Report stored bytes for compressed and sparse files, logical bytes otherwise."""
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    read_size = kernel.GetCompressedFileSizeW
    read_size.argtypes = (wt.LPCWSTR, ct.POINTER(wt.DWORD))
    read_size.restype = wt.DWORD
    high = wt.DWORD()
    full_path = path if path.startswith('\\\\?\\') else '\\\\?\\' + path
    ct.set_last_error(0)
    low = read_size(full_path, ct.byref(high))
    if low == 0xffffffff and ct.get_last_error():
        raise ct.WinError(ct.get_last_error())
    return (high.value << 32) | low


def recycle(path, hwnd):
    """Ask Windows Shell to recycle one file with its native confirmation UI."""
    ole = ct.windll.ole32
    shell = ct.windll.shell32
    check(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
    operation = ct.c_void_p()
    item = ct.c_void_p()
    try:
        clsid = guid('3ad05575-8857-4850-9277-11b85bdb8e09')
        iid = guid('947aab5f-0a5c-4c13-b4d6-4bf7836fc9f8')
        check(ole.CoCreateInstance(ct.byref(clsid), None, 1, ct.byref(iid), ct.byref(operation)))
        iid_item = guid('43826d1e-e718-42ee-bc55-a1e261c37bfe')
        check(shell.SHCreateItemFromParsingName(ct.c_wchar_p(path), None, ct.byref(iid_item), ct.byref(item)))
        # IFileOperation: SetOwnerWindow, SetOperationFlags, DeleteItem, PerformOperations.
        check(method(operation, 9, wt.HWND)(operation, hwnd))
        flags = 0x00080000 | 0x20000000 | 0x00004000 | 0x00001000
        check(method(operation, 5, wt.DWORD)(operation, flags))
        check(method(operation, 18, ct.c_void_p, ct.c_void_p)(operation, item, None))
        check(method(operation, 21)(operation))
        aborted = wt.BOOL()
        check(method(operation, 22, ct.POINTER(wt.BOOL))(operation, ct.byref(aborted)))
        if aborted.value or os.path.lexists(path):
            raise OSError(t('windows.recycle_cancelled'))
    finally:
        for pointer in (item, operation):
            if pointer:
                method(pointer, 2)(pointer)
        ole.CoUninitialize()
