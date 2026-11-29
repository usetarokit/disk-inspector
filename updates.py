"""Background update check against tarokit.com.

Fetches the static release.json manifest with zero telemetry or installation ID:
no file names, paths, user names, hardware details, or persistent identifiers are sent.
Turning off automatic checks in About stops all update requests.
"""

import json
import time
import urllib.parse
import urllib.request

import i18n

RELEASE_URL = 'https://tarokit.com/tarodisk/release.json'
CHECK_INTERVAL = 24 * 3600
TIMEOUT = 8

KEY_ENABLED = 'update_check'
KEY_LAST = 'update_last_check'
KEY_SKIPPED = 'update_skipped'

_ALLOWED_HOSTS = frozenset(('tarokit.com', 'www.tarokit.com'))


def enabled() -> bool:
    return i18n.read_settings().get(KEY_ENABLED, True) is not False


def set_enabled(value: bool) -> None:
    i18n.update_settings(**{KEY_ENABLED: bool(value)})


def skip(version: str) -> None:
    i18n.update_settings(**{KEY_SKIPPED: version})


def skipped() -> str:
    value = i18n.read_settings().get(KEY_SKIPPED, '')
    return value if isinstance(value, str) else ''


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
    last = i18n.read_settings().get(KEY_LAST, 0)
    try:
        last = float(last)
    except (TypeError, ValueError):
        last = 0
    now = time.time() if now is None else now
    return not (0 < now - last < CHECK_INTERVAL)


def _allowed_url(url, fallback='https://tarokit.com/'):
    """Allow only HTTPS links on tarokit.com or our GitHub repository."""
    if not isinstance(url, str) or not url or any(ch.isspace() or ord(ch) < 32 for ch in url):
        return fallback
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return fallback
    if parsed.scheme != 'https':
        return fallback
    host = (parsed.hostname or '').lower()
    if host in _ALLOWED_HOSTS:
        return url
    if host == 'github.com' and parsed.path.startswith(('/usetarokit/tarodisk', '/usetarokit/disk-inspector')):
        return url
    return fallback


def _get(url: str) -> dict:
    request = urllib.request.Request(url, headers={'User-Agent': 'TaroDisk', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        data = json.loads(response.read(64 * 1024).decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('unexpected response')
    return data


def check(current: str, *, manual: bool = False) -> dict:
    """Fetch release.json from tarokit.com. Raises OSError/ValueError on network or data errors.

    Returns {'latest', 'update', 'notes', 'url', 'setup'}. Meant to run on a worker thread.
    """
    lang = i18n.active_locale()
    raw = _get(RELEASE_URL)
    if not manual:
        i18n.update_settings(**{KEY_LAST: time.time()})
    latest = str(raw.get('version') or '')
    if not parse_version(latest):
        raise ValueError('no version in response')
    notes_map = raw.get('notes') or {}
    notes = (notes_map.get(lang) or notes_map.get('en') or '') if isinstance(notes_map, dict) else ''
    if not isinstance(notes, str):
        notes = ''
    pages = raw.get('pages') or {}
    page_url = (pages.get(lang) or pages.get('en')) if isinstance(pages, dict) else None
    url = _allowed_url(page_url, fallback='https://tarokit.com/')
    setup = _allowed_url(raw.get('setup'), fallback=None)
    return {'latest': latest, 'update': is_newer(latest, current), 'notes': notes[:400], 'url': url, 'setup': setup}
