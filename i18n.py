"""Internationalization (i18n) and bundled resource resolution for TaroKit Disk Inspector."""

import json
import os
import sys
import threading
from pathlib import Path

DATA_DIR = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'TaroKit' / 'DiskInspector'
SETTINGS_FILE = DATA_DIR / 'settings.json'

DEFAULT_LOCALE = 'zh-tw'
SUPPORTED_LOCALES = (
    ('zh-tw', '正體中文（台灣）'),
    ('zh-hk', '繁體中文（香港）'),
    ('zh-cn', '简体中文'),
    ('en', 'English'),
    ('ja', '日本語'),
    ('ko', '한국어'),
    ('es', 'Español'),
    ('pt-br', 'Português (Brasil)'),
)
SUPPORTED_CODES = {code for code, _ in SUPPORTED_LOCALES}
LOCALE_NAMES = dict(SUPPORTED_LOCALES)

FONTS = {
    'zh-tw': 'Microsoft JhengHei UI',
    'zh-hk': 'Microsoft JhengHei UI',
    'zh-cn': 'Microsoft YaHei UI',
    'ja': 'Yu Gothic UI',
    'ko': 'Malgun Gothic',
    'en': 'Segoe UI',
    'es': 'Segoe UI',
    'pt-br': 'Segoe UI',
}

_active = DEFAULT_LOCALE
_configured = 'auto'
_fallback_catalog: dict[str, str] = {}
_catalog: dict[str, str] = {}


def resource_path(*parts) -> Path:
    """Resolve a bundled resource path in both development and PyInstaller builds."""
    base = Path(sys._MEIPASS) if getattr(sys, 'frozen', False) and hasattr(sys, '_MEIPASS') else Path(__file__).resolve().parent
    return base.joinpath(*parts)


def normalize_locale(tag: str | None) -> str:
    """Map a Windows BCP-47 locale tag to one of SUPPORTED_CODES."""
    if not tag:
        return 'en'
    lower = tag.strip().replace('_', '-').lower()
    if lower in SUPPORTED_CODES:
        return lower
    parts = lower.split('-')
    lang = parts[0]
    if lang == 'zh':
        if any(part in ('hk', 'mo') for part in parts[1:]):
            return 'zh-hk'
        if any(part in ('tw', 'hant') for part in parts[1:]):
            return 'zh-tw'
        return 'zh-cn'
    if lang == 'ja':
        return 'ja'
    if lang == 'ko':
        return 'ko'
    if lang == 'es':
        return 'es'
    if lang == 'pt':
        return 'pt-br'
    if lang == 'en':
        return 'en'
    return 'en'


def detect_windows_locale() -> str:
    """Detect the current user's Windows UI display language."""
    try:
        import windows
        tag = windows.ui_language()
        if tag:
            return normalize_locale(tag)
    except Exception:
        pass
    try:
        import locale
        tag = locale.getlocale()[0]
        if tag:
            return normalize_locale(tag)
    except Exception:
        pass
    return DEFAULT_LOCALE


def _load_json(code: str) -> dict[str, str]:
    path = resource_path('locales', f'{code}.json')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_SETTINGS_LOCK = threading.Lock()


def read_settings() -> dict:
    """Thread-safe read of SETTINGS_FILE; returns {} if missing or invalid."""
    with _SETTINGS_LOCK:
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}


def update_settings(**changes) -> None:
    """Thread-safe, atomic merge-update of SETTINGS_FILE."""
    with _SETTINGS_LOCK:
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding='utf-8')) if SETTINGS_FILE.is_file() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data.update(changes)
        try:
            SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
            pending = SETTINGS_FILE.with_suffix('.json.tmp')
            pending.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(pending, SETTINGS_FILE)
        except OSError:
            pass


def _read_setting() -> str:
    value = read_settings().get('language', 'auto')
    if isinstance(value, str) and (value == 'auto' or value in SUPPORTED_CODES):
        return value
    return 'auto'


def init(setting: str | None = None) -> str:
    """Initialize or reload active translations."""
    global _active, _configured, _fallback_catalog, _catalog
    _configured = setting if setting in ('auto', *SUPPORTED_CODES) else _read_setting()
    _active = detect_windows_locale() if _configured == 'auto' else _configured
    _fallback_catalog = _load_json(DEFAULT_LOCALE)
    _catalog = _fallback_catalog if _active == DEFAULT_LOCALE else _load_json(_active)
    return _active


def set_locale(setting: str) -> str:
    """Persist language preference ('auto' or a supported code) and reload catalog."""
    if setting != 'auto' and setting not in SUPPORTED_CODES:
        setting = 'auto'
    update_settings(language=setting)
    return init(setting)


def active_locale() -> str:
    return _active


def configured_locale() -> str:
    return _configured


def ui_font() -> str:
    return FONTS.get(_active, 'Segoe UI')


def t(key: str, **kwargs) -> str:
    """Translate key with fallback to DEFAULT_LOCALE and safe placeholder formatting."""
    text = _catalog.get(key)
    if text is None or text == '':
        text = _fallback_catalog.get(key)
    if text is None or text == '':
        return f'[MISSING: {key}]'
    if kwargs:
        try:
            return text.format(**kwargs)
        except (KeyError, ValueError, IndexError):
            fallback = _fallback_catalog.get(key, text)
            try:
                return fallback.format(**kwargs)
            except (KeyError, ValueError, IndexError):
                return text
    return text


init()
