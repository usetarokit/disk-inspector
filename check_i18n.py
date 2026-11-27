"""Verify i18n completeness, placeholder consistency, and code key references.

Run with: py -3.12 check_i18n.py
Exit code 0 means all locales are complete and consistent.
"""

import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCALES_DIR = ROOT / 'locales'
BASE_LOCALE = 'zh-tw'
REQUIRED_LOCALES = ('zh-tw', 'zh-hk', 'zh-cn', 'en', 'ja', 'ko', 'es', 'pt-br')
PLACEHOLDER_RE = re.compile(r'\{([a-zA-Z_][a-zA-Z0-9_]*)(?:[^}]*)\}')


def extract_placeholders(text: str) -> set[str]:
    cleaned = text.replace('{{', '').replace('}}', '')
    return set(PLACEHOLDER_RE.findall(cleaned))


def scan_code_keys() -> dict[str, list[tuple[str, int]]]:
    """Collect all literal t('key', ...) calls across project .py files."""
    found: dict[str, list[tuple[str, int]]] = {}
    for path in sorted(ROOT.glob('*.py')):
        if path.name in ('check_i18n.py', 'i18n.py'):
            continue
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                is_t = (isinstance(func, ast.Name) and func.id == 't') or (
                    isinstance(func, ast.Attribute) and func.attr == 't'
                )
                if is_t and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                    found.setdefault(node.args[0].value, []).append((path.name, node.lineno))
    return found


def main() -> int:
    errors: list[str] = []

    catalogs: dict[str, dict[str, str]] = {}
    for code in REQUIRED_LOCALES:
        path = LOCALES_DIR / f'{code}.json'
        if not path.is_file():
            errors.append(f'Missing locale file: {path.name}')
            continue
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            errors.append(f'Invalid JSON in {path.name}: {exc}')
            continue
        if not isinstance(data, dict):
            errors.append(f'{path.name} root must be a JSON object')
            continue
        catalogs[code] = data

    if BASE_LOCALE not in catalogs:
        for err in errors:
            print(f'[ERROR] {err}')
        return 1

    base = catalogs[BASE_LOCALE]
    base_keys = set(base.keys())

    # 1. Check all locale files match base keys, non-empty values, and matching placeholders.
    for code, data in catalogs.items():
        keys = set(data.keys())
        missing = sorted(base_keys - keys)
        extra = sorted(keys - base_keys)
        if missing:
            errors.append(f'{code}.json missing {len(missing)} key(s): {", ".join(missing[:10])}'
                          + (' ...' if len(missing) > 10 else ''))
        if extra:
            errors.append(f'{code}.json has {len(extra)} extra key(s): {", ".join(extra[:10])}'
                          + (' ...' if len(extra) > 10 else ''))
        for key, value in data.items():
            if not isinstance(value, str) or not value.strip():
                errors.append(f'{code}.json key "{key}" has empty or non-string value')
                continue
            if key in base:
                expected_ph = extract_placeholders(base[key])
                actual_ph = extract_placeholders(value)
                if expected_ph != actual_ph:
                    errors.append(
                        f'{code}.json key "{key}" placeholder mismatch: expected {sorted(expected_ph)}, got {sorted(actual_ph)}'
                    )

    # 2. Check all literal t('...') keys referenced in code exist in base locale.
    code_keys = scan_code_keys()
    for key, locations in sorted(code_keys.items()):
        if key not in base_keys:
            locs = ', '.join(f'{name}:{line}' for name, line in locations[:5])
            errors.append(f'Code references missing key "{key}" at {locs}')

    if errors:
        print(f'i18n check FAILED ({len(errors)} issue(s)):')
        for err in errors:
            print(f'  - {err}')
        return 1

    print(f'i18n check PASSED: {len(catalogs)} locales x {len(base_keys)} keys, {len(code_keys)} static code keys verified.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
