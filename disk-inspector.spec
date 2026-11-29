# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onedir build spec for TaroKit Disk Inspector."""

import sys
from pathlib import Path

ROOT = Path(SPECPATH)
SCANNER_EXE = ROOT / 'native' / 'tarodisk-scanner' / 'target' / 'release' / 'tarodisk-scanner.exe'
if not SCANNER_EXE.is_file():
    raise FileNotFoundError(f'Missing native scanner executable: {SCANNER_EXE}')

a = Analysis(
    [str(ROOT / 'app.py')],
    pathex=[str(ROOT)],
    binaries=[(str(SCANNER_EXE), '.')],
    datas=[
        (str(ROOT / 'LICENSE'), '.'),
        (str(Path(sys.base_prefix) / 'LICENSE.txt'), 'licenses/python'),
        (str(ROOT / 'assets'), 'assets'),
        (str(ROOT / 'locales'), 'locales'),
    ],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pytest', 'unittest', 'pydoc', 'doctest'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='TaroKitDiskInspector',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / 'assets' / 'disk-inspector.ico'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name='TaroKitDiskInspector',
)
