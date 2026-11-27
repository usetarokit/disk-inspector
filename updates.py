"""Background update check against tarokit.com.

The request carries only the app version, the UI language and a random installation ID that is
generated locally (no file names, paths, user names or hardware details). The server hashes the
ID before storing it, so it can count daily active installs without identifying anyone. Turning
off automatic checks in About stops all of it; a manual check then sends no installation ID.
"""

import json
import secrets
import time
import urllib.parse
import urllib.request

import i18n

API_URL = 'https://tarokit.com/api/disk-inspector/version'
FALLBACK_URL = 'https://tarokit.com/disk-inspector/release.json'
CHECK_INTERVAL = 24 * 3600
TIMEOUT = 8

KEY_ENABLED = 'update_check'
KEY_INSTALL = 'install_id'
KEY_LAST = 'update_last_check'
KEY_SKIPPED = 'update_skipped'


def _read() -> dict:
    try:
        data = json.loads(i18n.SETTINGS_FILE.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(**changes) -> None:
    data = _read()
    data.update(changes)
    try:
        i18n.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        i18n.SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass


def enabled() -> bool:
    return _read().get(KEY_ENABLED, True) is not False


def set_enabled(value: bool) -> None:
    _write(**{KEY_ENABLED: bool(value)})


def skip(version: str) -> None:
    _write(**{KEY_SKIPPED: version})


def skipped() -> str:
    value = _read().get(KEY_SKIPPED, '')
    return value if isinstance(value, str) else ''


def install_id() -> str:
    value = _read().get(KEY_INSTALL)
    if isinstance(value, str) and len(value) == 32 and all(ch in '0123456789abcdef' for ch in value):
        return value
    value = secrets.token_hex(16)
    _write(**{KEY_INSTALL: value})
    return value


def parse_version(text) -> tuple[int, ...]:
    parts = str(text or '').strip().lstrip('vV').split('.')
    try:
        return tuple(int(part) for part in parts[:3]) if len(parts) == 3 else ()
    except ValueError:
        return ()


def is_newer(latest, current) -> bool:
    a, b = parse_version(latest), parse_version(current)
    return bool(a and b and a > b)


def due(now: float | None = None) -> bool:
    if not enabled():
        return False
    last = _read().get(KEY_LAST, 0)
    try:
        last = float(last)
    except (TypeError, ValueError):
        last = 0
    now = time.time() if now is None else now
    return not (0 < now - last < CHECK_INTERVAL)


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={'User-Agent': 'TaroKitDiskInspector', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = json.loads(response.read(64 * 1024).decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('unexpected response')
    return data


def check(current: str, *, manual: bool = False) -> dict:
    """Ask tarokit.com for the latest release. Raises OSError/ValueError on network or data errors.

    Returns {'latest', 'update', 'notes', 'url', 'setup'}. Meant to run on a worker thread.
    """
    lang = i18n.active_locale()
    params = {'v': current, 'lang': lang}
    if enabled():
        params['id'] = install_id()
    try:
        data = _get(f'{API_URL}?{urllib.parse.urlencode(params)}')
    except (OSError, ValueError):
        # The static file is served even if the function is down; it has no counting.
        raw = _get(FALLBACK_URL)
        data = {
            'latest': raw.get('version'),
            'notes': (raw.get('notes') or {}).get(lang, ''),
            'url': (raw.get('pages') or {}).get(lang) or (raw.get('pages') or {}).get('en'),
            'setup': raw.get('setup'),
        }
    if not manual:
        _write(**{KEY_LAST: time.time()})
    latest = str(data.get('latest') or '')
    if not parse_version(latest):
        raise ValueError('no version in response')
    url = data.get('url')
    if not (isinstance(url, str) and url.startswith('https://')):
        url = 'https://tarokit.com/'
    notes = data.get('notes') if isinstance(data.get('notes'), str) else ''
    return {'latest': latest, 'update': is_newer(latest, current), 'notes': notes[:400], 'url': url,
            'setup': data.get('setup') if isinstance(data.get('setup'), str) else None}
