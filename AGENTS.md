# Project Rules for AI Agents (TaroKit Disk Inspector)

## Internationalization (i18n) — Mandatory

This project supports **8 locales** under `locales/`:
- `zh-tw.json` (source / fallback)
- `zh-hk.json`
- `zh-cn.json`
- `en.json`
- `ja.json`
- `ko.json`
- `es.json`
- `pt-br.json`

Whenever you add or modify any user-facing text:
1. **Never hardcode UI strings** in `.py` files. Always call `t('some.key', ...)` from `i18n.py`.
2. **Keep business logic decoupled from display strings**: use stable internal codes (`'green'`, `'amber'`, `'red'`, `'unused'`, `'all'`, etc.) for dict keys, SQLite queries, and conditionals; only call `t(...)` at the UI/rendering layer.
3. **Update all 8 locale files** in `locales/` in the same change whenever you add, rename, or remove a key. Preserve `{placeholder}` names identically across all locales.
4. **Always run the checker before finishing**:
   ```powershell
   py -3.12 check_i18n.py
   ```
   A task is NOT complete unless `check_i18n.py` exits with code `0`.

## Packaging & Resource Paths

- Never resolve bundled files (`assets/`, `locales/`) directly from `Path(__file__).parent`. Always use `i18n.resource_path(...)` so both `py -3.12 app.py` and PyInstaller builds work identically.
- Store all user data (SQLite databases, `settings.json`, caches) in `%LOCALAPPDATA%\TaroKit\DiskInspector` so installer upgrades never overwrite user data.
- Never change the `AppId` in `installer.iss` so version upgrades cleanly replace previous versions.

## Versioning

- Stay on the `0.3.x` series (`0.3.0`, `0.3.1`, `0.3.2`, ...) for releases. Never bump the version to `0.4.0` unless explicitly instructed by the user.
