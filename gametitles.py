"""Localized game titles: a built-in table for common games plus an opt-in Steam store lookup.

Display order is: curated table (locales/*.json), then the bundled Steam top-game names
(assets/steam-titles.json, rebuilt with tools/fetch_steam_titles.py), then a name the user fetched
online for the current language, then the name found on disk. Nothing here goes online unless
lookup() is called, which only happens when the user presses the lookup button.
"""

import json
import os
import re
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

import i18n
from i18n import t

CACHE_FILE = i18n.DATA_DIR / 'game-names.json'
DETAILS_URL = 'https://store.steampowered.com/api/appdetails'
SEARCH_URL = 'https://store.steampowered.com/api/storesearch/'
STEAM_LANGUAGES = {
    'zh-tw': 'tchinese', 'zh-hk': 'tchinese', 'zh-cn': 'schinese', 'en': 'english',
    'ja': 'japanese', 'ko': 'koreana', 'es': 'spanish', 'pt-br': 'brazilian',
}
TIMEOUT = 10
PAUSE = 0.5

# slug: (Steam app IDs, names or folder names that identify the game)
# The displayed text lives in locales/*.json under games.title.<slug>.
TITLES = {
    'genshin': ((), ('Genshin Impact', 'Genshin Impact game', 'YuanShen', '原神')),
    'starrail': ((), ('Honkai: Star Rail', 'Star Rail', 'Star Rail Games', '崩壞：星穹鐵道', '崩坏：星穹铁道')),
    'zzz': ((), ('Zenless Zone Zero', 'ZenlessZoneZero Game', '絕區零', '绝区零')),
    'bh3': ((), ('Honkai Impact 3', 'Honkai Impact 3rd', 'BH3', '崩壞3rd', '崩壞3', '崩坏3')),
    'nte': ((), ('Neverness To Everness', 'NTE: Neverness to Everness', '異環', '异环')),
    'wuwa': ((3513350,), ('Wuthering Waves', 'Wuthering Waves Game', '鳴潮', '鸣潮')),
    'wwm': ((3564740,), ('Where Winds Meet', '燕雲十六聲', '燕云十六声')),
    'endfield': ((), ('Arknights: Endfield', 'Endfield Game', '明日方舟：終末地', '明日方舟：终末地')),
    'tof': ((), ('Tower of Fantasy', '幻塔')),
    'pgr': ((), ('Punishing: Gray Raven', '戰雙帕彌什', '战双帕弥什')),
    'nikki': ((), ('Infinity Nikki', '無限暖暖', '无限暖暖')),
    'nikke': ((), ('Goddess of Victory: NIKKE', 'NIKKE', '勝利女神：妮姬')),
    'snowbreak': ((), ('Snowbreak: Containment Zone', 'Snowbreak', '塵白禁區', '尘白禁区')),
    'ff7rebirth': ((2909400,), ('FINAL FANTASY VII REBIRTH',)),
    'ff7remake': ((1462040,), ('FINAL FANTASY VII REMAKE INTERGRADE', 'FINAL FANTASY VII REMAKE')),
    'ff14': ((39210,), ('FINAL FANTASY XIV Online', 'FINAL FANTASY XIV', 'FINAL FANTASY XIV - A Realm Reborn')),
    'mhwilds': ((2246340,), ('Monster Hunter Wilds',)),
    'mhworld': ((582010,), ('Monster Hunter: World',)),
    'mhrise': ((1446780,), ('MONSTER HUNTER RISE',)),
    'cyberpunk2077': ((1091500,), ('Cyberpunk 2077', '電馭叛客 2077', '赛博朋克 2077')),
    'hogwarts': ((990080,), ('Hogwarts Legacy', 'HogwartsLegacy', '霍格華茲的傳承', '霍格沃茨之遗')),
    'dworigins': ((2384580,), ('DYNASTY WARRIORS: ORIGINS', 'DWORIGINS')),
    'silenthillf': ((2947440,), ('SILENT HILL f',)),
    'silksong': ((1030300,), ('Hollow Knight: Silksong',)),
    'hollowknight': ((367520,), ('Hollow Knight',)),
    'devotion': ((1006510,), ('Devotion', '還願', '还愿')),
    'eldenring': ((1245620,), ('ELDEN RING',)),
    'nightreign': ((2622380,), ('ELDEN RING NIGHTREIGN',)),
    'wukong': ((2358720,), ('Black Myth: Wukong', 'BlackMythWukong', '黑神話：悟空', '黑神话：悟空')),
    'bg3': ((1086940,), ("Baldur's Gate 3", 'Baldurs Gate 3')),
    'witcher3': ((292030,), ('The Witcher 3: Wild Hunt', 'The Witcher 3', 'The Witcher 3 Wild Hunt')),
    'rdr2': ((1174180,), ('Red Dead Redemption 2',)),
    'gtav': ((271590, 3240220), ('Grand Theft Auto V', 'Grand Theft Auto V Legacy', 'Grand Theft Auto V Enhanced', 'GTAV')),
    'pubg': ((578080,), ('PUBG: BATTLEGROUNDS', 'PUBG')),
    'apex': ((1172470,), ('Apex Legends',)),
    'lol': ((), ('League of Legends',)),
    'valorant': ((), ('VALORANT',)),
    'overwatch': ((2357570,), ('Overwatch', 'Overwatch 2')),
    'diablo4': ((2344520,), ('Diablo IV',)),
    'wow': ((), ('World of Warcraft',)),
    'poe': ((238960,), ('Path of Exile',)),
    'poe2': ((2694490,), ('Path of Exile 2',)),
    'palworld': ((1623730,), ('Palworld',)),
    'stardew': ((413150,), ('Stardew Valley',)),
    'terraria': ((105600,), ('Terraria',)),
    'maplestory': ((216150,), ('MapleStory',)),
    'blackdesert': ((582660,), ('Black Desert', 'Black Desert Online', '黑色沙漠')),
}
HOYO_BIZ = {'hk4e': 'genshin', 'hkrpg': 'starrail', 'nap': 'zzz', 'bh3': 'bh3'}


def key_of(name):
    """Compare names ignoring case, width, spacing, punctuation and trademark signs."""
    text = unicodedata.normalize('NFKC', re.sub('[™®©]', '', name or '')).casefold()
    return ''.join(ch for ch in text if ch.isalnum())


_BY_APPID = {str(appid): slug for slug, (appids, _) in TITLES.items() for appid in appids}
_BY_NAME = {key_of(alias): slug for slug, (_, aliases) in TITLES.items() for alias in aliases}
_cache = None


def _load_bundled():
    try:
        data = json.loads(i18n.resource_path('assets', 'steam-titles.json').read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


# Steam app ID -> {Steam language: name}; languages that match English are omitted.
_BUNDLED = _load_bundled()
_BUNDLED_BY_NAME = {key_of(name): appid for appid, names in _BUNDLED.items() for name in names.values()}


def identify(game):
    """Return the built-in title slug for a game, or ''."""
    appid = str(game.appid or '')
    if game.platform == 'steam' and appid in _BY_APPID:
        return _BY_APPID[appid]
    if game.platform == 'hoyoplay':
        for prefix, slug in HOYO_BIZ.items():
            if appid.lower().startswith(prefix):
                return slug
    for candidate in (game.name, os.path.basename(os.path.normpath(game.path))):
        slug = _BY_NAME.get(key_of(candidate))
        if slug:
            return slug
    return ''


def bundled_id(game):
    """Return the app ID of a game in the bundled Steam list, or ''."""
    if game.platform == 'steam' and game.appid:
        return str(game.appid) if str(game.appid) in _BUNDLED else ''
    for candidate in (game.name, os.path.basename(os.path.normpath(game.path))):
        appid = _BUNDLED_BY_NAME.get(key_of(candidate))
        if appid:
            return appid
    return ''


def language():
    return STEAM_LANGUAGES.get(i18n.active_locale(), 'english')


def _lookup_id(game):
    """Stable cache key that does not depend on the UI language."""
    if game.platform == 'steam' and game.appid:
        return f'steam:{game.appid}'
    return f'name:{key_of(game.name)}'


def _load():
    global _cache
    if _cache is None:
        try:
            data = json.loads(CACHE_FILE.read_text(encoding='utf-8'))
            _cache = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _cache = {}
    return _cache


def _save():
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        pending = CACHE_FILE.with_suffix('.json.tmp')
        pending.write_text(json.dumps(_load(), ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(pending, CACHE_FILE)
    except OSError:
        pass


def fetched(game, lang=None):
    names = _load().get(lang or language())
    return names.get(_lookup_id(game), '') if isinstance(names, dict) else ''


def display_name(game):
    """The game's name in the current UI language."""
    slug = identify(game)
    if slug:
        return t(f'games.title.{slug}')
    appid = bundled_id(game)
    if appid:
        names = _BUNDLED[appid]
        return names.get(language()) or names.get('english') or game.name
    return fetched(game) or game.name


def pending(games):
    """Games an online lookup could still help with in the current language."""
    lang = language()
    cached = _load().get(lang)
    names = cached if isinstance(cached, dict) else {}
    return [game for game in games if not identify(game) and not bundled_id(game) and _lookup_id(game) not in names]


def _get(url, params):
    request = urllib.request.Request(
        f'{url}?{urllib.parse.urlencode(params)}',
        headers={'User-Agent': 'TaroKitDiskInspector', 'Accept': 'application/json'},
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return json.loads(response.read(1024 * 1024).decode('utf-8'))


def _find_appid(name):
    """Search the Steam store; accept only an exact name match to avoid wrong titles."""
    data = _get(SEARCH_URL, {'term': name, 'l': 'english', 'cc': 'US'})
    wanted = key_of(name)
    for item in data.get('items') or []:
        if item.get('type') == 'app' and key_of(item.get('name')) == wanted:
            return str(item.get('id') or '')
    return ''


def _store_name(appid, lang):
    entry = _get(DETAILS_URL, {'appids': appid, 'l': lang, 'filters': 'basic'}).get(str(appid)) or {}
    if not entry.get('success'):
        return ''
    name = (entry.get('data') or {}).get('name')
    if not isinstance(name, str):
        return ''
    return ' '.join(re.sub('[™®©]', '', name).split())[:200]


def lookup(games, cancel, progress):
    """Fetch names for the current language from the Steam store. Run on a worker thread.

    Sends only a Steam app ID, or the game name for non-Steam games. Returns
    (found, missing, error) where error is '', 'limited' or 'network'.
    """
    lang = language()
    todo = pending(games)
    found = missing = 0
    error = ''
    for index, game in enumerate(todo, 1):
        if cancel.is_set():
            break
        progress(index, len(todo))
        try:
            appid = str(game.appid) if game.platform == 'steam' and game.appid else _find_appid(game.name)
            name = _store_name(appid, lang) if appid else ''
        except urllib.error.HTTPError as exc:
            error = 'limited' if exc.code == 429 else 'network'
            break
        except (OSError, ValueError, AttributeError):
            error = 'network'
            break
        if name:
            _load().setdefault(lang, {})[_lookup_id(game)] = name
            found += 1
        else:
            _load().setdefault(lang, {})[_lookup_id(game)] = ''
            missing += 1
        time.sleep(PAUSE)
    if found or missing:
        _save()
    return found, missing, error
