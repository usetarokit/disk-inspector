"""Rebuild assets/steam-titles.json: localized store names for the top Steam games.

Developer tool, not part of the app. Run before a release: py -3.12 tools/fetch_steam_titles.py

Ranking: Steam's official most-played chart first, then SteamSpy's two-week, all-time and
owner rankings until COUNT games are collected. Non-game software is skipped.
"""

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

COUNT = 200
BATCH = 50
LANGUAGES = ('english', 'tchinese', 'schinese', 'japanese', 'koreana', 'spanish', 'brazilian')
OUTPUT = Path(__file__).resolve().parent.parent / 'assets' / 'steam-titles.json'
CHARTS_URL = 'https://api.steampowered.com/ISteamChartsService/GetMostPlayedGames/v1/'
ITEMS_URL = 'https://api.steampowered.com/IStoreBrowseService/GetItems/v1/'
STEAMSPY_URL = 'https://steamspy.com/api.php?request='


def get(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'TaroKitDiskInspector', 'Accept': 'application/json'})
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def candidates():
    seen = set()

    def fresh(ids):
        for appid in ids:
            if appid not in seen:
                seen.add(appid)
                yield appid

    yield from fresh(row['appid'] for row in get(CHARTS_URL)['response']['ranks'])
    for query in ('top100in2weeks', 'top100forever', 'all&page=0'):
        yield from fresh(int(appid) for appid in get(STEAMSPY_URL + query))


def items(appids, language):
    query = {'ids': [{'appid': appid} for appid in appids],
             'context': {'language': language, 'country_code': 'US'}, 'data_request': {}}
    data = get(f'{ITEMS_URL}?{urllib.parse.urlencode({"input_json": json.dumps(query)})}')
    time.sleep(1)
    return {item['appid']: item for item in data['response'].get('store_items', [])
            if item.get('success') == 1 and item.get('appid')}


def clean(name):
    text = ' '.join(re.sub('[™®©]', '', name or '').split())
    # Some publishers wrap the whole title in quotation brackets.
    for left, right in ('《》', '「」', '『』'):
        if text.startswith(left) and text.endswith(right) and text.count(left) == 1:
            text = text[1:-1].strip()
    return text


def main():
    ranked, english, batch = [], {}, []

    def take(batch):
        found = items(batch, 'english')
        for appid in batch:
            item = found.get(appid)
            if item and item.get('type') == 0 and clean(item.get('name')) and len(ranked) < COUNT:
                ranked.append(appid)
                english[appid] = clean(item['name'])

    for appid in candidates():
        batch.append(appid)
        if len(batch) == BATCH:
            take(batch)
            batch = []
        if len(ranked) >= COUNT:
            break
    if batch and len(ranked) < COUNT:
        take(batch)

    titles = {str(appid): {'english': english[appid]} for appid in ranked}
    for language in LANGUAGES[1:]:
        for start in range(0, len(ranked), BATCH):
            for appid, item in items(ranked[start:start + BATCH], language).items():
                name = clean(item.get('name'))
                # Store only names that differ from English to keep the file small.
                if name and name != english.get(appid):
                    titles[str(appid)][language] = name

    OUTPUT.write_text(json.dumps(titles, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    print(f'{len(titles)} games written to {OUTPUT}')
    for language in LANGUAGES[1:]:
        print(f'  {language}: {sum(language in names for names in titles.values())} localized')


if __name__ == '__main__':
    main()
