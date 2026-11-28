"""Numbers behind the dashboard page. No Tk here, so everything can be tested on its own.

Only saved results are read; nothing in this module scans a drive. Every section is
None when there is no usable saved result, so the page never shows "unknown" as zero.
"""

import json
from pathlib import Path

import aimodels
import cleaners
import engine

GB = 1024 ** 3
FULL_RATIO = 0.90
WARN_RATIO = 0.75
SUGGEST_MINIMUM = GB
MAX_SUGGESTIONS = 3
TREND_FOLDERS = 5
CACHE_NAMES = ('quick', 'projects', 'aimodels', 'games', 'last-cleanup')


def read_cache(directory, name):
    """Return (time, data, partial) for a saved page result, or (None, None, False)."""
    try:
        cached = json.loads((Path(directory) / f'{name}.json').read_text(encoding='utf-8'))
        return float(cached['time']), cached['data'], bool(cached.get('partial'))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None, None, False


def _size(value):
    return value if isinstance(value, (int, float)) and value > 0 else 0


def quick_summary(directory):
    when, data, partial = read_cache(directory, 'quick')
    measures = data.get('measures') if isinstance(data, dict) else None
    if not isinstance(measures, dict) or not measures:
        return None
    totals = {cleaners.SAFE: 0, cleaners.COST: 0}
    for key, values in measures.items():
        target = cleaners.BY_KEY.get(key)
        if target is not None and target.safety in totals and isinstance(values, dict):
            totals[target.safety] += _size(values.get('eligible'))
    missing = any(target.key not in measures for target in cleaners.CATALOG)
    return {'time': when, 'partial': partial or missing,
            'safe': totals[cleaners.SAFE], 'cost': totals[cleaners.COST]}


def projects_summary(directory, stale_days):
    when, data, partial = read_cache(directory, 'projects')
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    total = stale = stale_count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        size = _size(item.get('size'))
        total += size
        if size and _size(item.get('idle_days')) >= stale_days:
            stale += size
            stale_count += 1
    return {'time': when, 'partial': partial, 'total': total, 'stale': stale, 'stale_count': stale_count}


def ai_summary(directory):
    when, data, partial = read_cache(directory, 'aimodels')
    models = aimodels.load_inventory(data)
    if models is None:
        return None
    return {'time': when, 'partial': partial, 'count': len(models),
            'total': sum(_size(model.size) for model in models),
            'duplicates': sum(_size(model.size) for model in models if model.duplicate_of)}


def games_summary(directory):
    when, data, partial = read_cache(directory, 'games')
    if not isinstance(data, list):
        return None
    rows = [row for row in data if isinstance(row, dict)]
    by_drive = {}
    for row in rows:
        drive = str(row.get('drive') or '').upper()
        by_drive[drive] = by_drive.get(drive, 0) + _size(row.get('size'))
    return {'time': when, 'partial': partial, 'count': len(rows),
            'total': sum(by_drive.values()), 'by_drive': by_drive}


def cleanup_summary(directory):
    when, data, _ = read_cache(directory, 'last-cleanup')
    items = data.get('items') if isinstance(data, dict) else None
    if not isinstance(items, list):
        return None
    items = [item for item in items if isinstance(item, dict)]
    return {'time': when,
            'bytes': sum(_size(item.get('bytes')) for item in items),
            'completed': sum(item.get('status') == 'completed' for item in items),
            'total': len(items)}


def drive_summary(roots, usage):
    """usage is shutil.disk_usage (injected so tests need no real drives)."""
    drives = []
    for root in roots:
        try:
            result = usage(root)
        except OSError:
            continue
        if result.total > 0:
            drives.append({'root': root, 'total': result.total, 'free': result.free,
                           'ratio': max(0.0, min(1.0, (result.total - result.free) / result.total))})
    return drives


def summarize(directory, stale_days):
    return {'quick': quick_summary(directory), 'projects': projects_summary(directory, stale_days),
            'ai': ai_summary(directory), 'games': games_summary(directory),
            'cleanup': cleanup_summary(directory)}


def suggestions(summary, drives, scan, duplicate_bytes):
    """Return up to MAX_SUGGESTIONS of (code, page, values), most useful first.

    scan is None when there is no saved disk scan; duplicate_bytes is None when
    there is no duplicate result for it.
    """
    found = []
    full = sorted((drive for drive in drives if drive['ratio'] >= FULL_RATIO),
                  key=lambda drive: drive['ratio'], reverse=True)
    quick, projects, ai, games = (summary.get(key) for key in ('quick', 'projects', 'ai', 'games'))

    if quick and quick['safe'] > 0:
        if full:
            found.append(('full_drive', 'quick', {'drive': full[0]['root'], 'size': quick['safe']}))
        elif quick['safe'] >= SUGGEST_MINIMUM:
            found.append(('safe_cache', 'quick', {'size': quick['safe']}))
    if projects and projects['stale'] >= SUGGEST_MINIMUM:
        found.append(('stale_projects', 'projects', {'count': projects['stale_count'], 'size': projects['stale']}))
    if ai and ai['duplicates'] >= SUGGEST_MINIMUM:
        found.append(('ai_duplicates', 'ai', {'size': ai['duplicates']}))
    if games:
        for drive in full:
            size = games['by_drive'].get(drive['root'].upper(), 0)
            if size >= SUGGEST_MINIMUM:
                found.append(('games_full_drive', 'games', {'drive': drive['root'], 'size': size}))
                break
    if scan is None:
        found.append(('need_scan', 'overview', {}))
    elif duplicate_bytes is None:
        found.append(('need_compare', 'dupes', {}))
    return found[:MAX_SUGGESTIONS]


# ---- Space trend, read from the small summary each completed scan leaves behind ----

def trend_files(directory, scan_date):
    """Summaries with the same scan scope as the current scan, oldest first: [(captured_ns, path)].

    Empty until the current scan has its own summary.
    """
    folder = engine.trends_dir(directory)
    if not scan_date or not folder.is_dir():
        return []
    current = next(iter(folder.glob(f'*-{int(scan_date)}.json')), None)
    if current is None:
        return []
    scope = current.stem.rsplit('-', 1)[0]
    found = []
    for path in folder.glob(f'{scope}-*.json'):
        try:
            captured = int(path.stem.rsplit('-', 1)[1])
        except ValueError:
            continue
        if captured <= scan_date:
            found.append((captured, path))
    return sorted(found)


def trend(files):
    """Total size at each saved scan, plus the folders that grew most since the previous one."""
    points, latest, previous = [], None, None
    for captured, path in files:
        try:
            record = json.loads(path.read_text(encoding='utf-8'))
            total, folders = int(record['total']), dict(record['folders'])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        previous, latest = latest, (captured, folders)
        points.append((captured, total))
    growth, since = [], None
    if previous is not None:
        since = previous[0]
        before = {path.casefold(): size for path, size in previous[1].items()}
        changes = ((path, size - before.get(path.casefold(), 0)) for path, size in latest[1].items())
        growth = sorted((change for change in changes if change[1] >= engine.TREND_MINIMUM),
                        key=lambda change: change[1], reverse=True)[:TREND_FOLDERS]
    return {'points': points, 'growth': growth, 'since': since}
