"""Command-line disk inventory with optional JSON Lines diagnostics."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time

import engine
import i18n


def main():
    i18n.init()
    parser = argparse.ArgumentParser()
    parser.add_argument('roots', nargs='+', type=Path)
    parser.add_argument('--log', type=Path, metavar='FILE', help=i18n.t('cli.scan_log'))
    parser.add_argument('--standard', action='store_true', help=i18n.t('cli.standard_scan'))
    parser.add_argument('--db', type=Path, metavar='FILE')
    parser.add_argument('--prev', type=Path, metavar='FILE')
    parser.add_argument('--python', action='store_true')
    args = parser.parse_args()
    roots = [str(path.absolute()) for path in args.roots]
    started = time.perf_counter()
    last_progress = started
    skipped_roots = 0
    preview_seconds = None

    with ExitStack() as stack:
        stream = stack.enter_context(args.log.open('x', encoding='utf-8')) if args.log else None

        def emit(event, **fields):
            nonlocal skipped_roots
            if event == 'root_skipped':
                skipped_roots += 1
            if stream:
                record = dict(event=event, elapsed_seconds=round(time.perf_counter() - started, 6), **fields)
                print(json.dumps(record, ensure_ascii=False), file=stream, flush=True)

        def progress(count, size, skipped, path):
            nonlocal last_progress
            now = time.perf_counter()
            if stream and now - last_progress >= 5:
                emit('progress', files=count, bytes=size, skipped=skipped)
                last_progress = now

        def stage(root, message, selected):
            nonlocal last_progress
            now = time.perf_counter()
            if not selected and now - last_progress >= 5:
                emit('mft_progress', root=root, detail=message)
                last_progress = now

        def on_preview(payload):
            nonlocal preview_seconds
            preview_seconds = round(time.perf_counter() - started, 6)
            if stream:
                emit('preview_ready', preview_seconds=preview_seconds, elapsed=payload.get('elapsed'))

        emit('start', roots=roots, fast=not args.standard)
        try:
            for root in roots:
                if not Path(root).is_dir():
                    raise NotADirectoryError(root)
            i18n.DATA_DIR.mkdir(parents=True, exist_ok=True)
            is_drive_root = bool(roots) and all(
                len(os.path.splitdrive(r)[0]) == 2 and os.path.splitdrive(r)[1] == os.sep
                for r in roots
            )
            excludes = [i18n.DATA_DIR]
            if args.log and not is_drive_root:
                excludes.append(args.log.absolute())
            if args.db:
                dest = args.db.absolute()
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    dest.unlink()
                Path(str(dest) + '.seal').unlink(missing_ok=True)
                if not is_drive_root:
                    excludes.append(dest)
                preview_path = dest.with_name(dest.stem + '.preview.sqlite')
                files, size, skipped, info = engine.scan_to_file(
                    dest, roots, threading.Event(), progress, excludes, fast=not args.standard,
                    stage=stage if stream else None, trace=emit if stream else None,
                    cache_dir=i18n.DATA_DIR, previous_db=args.prev,
                    preview_db=preview_path, on_preview=on_preview,
                    phase=(lambda code: emit('phase', phase=code)) if stream else None,
                    force_python=args.python,
                )
                preview_path.unlink(missing_ok=True)
            else:
                with tempfile.TemporaryDirectory(dir=i18n.DATA_DIR) as temp:
                    dest = Path(temp) / 'inventory.sqlite'
                    files, size, skipped, info = engine.scan_to_file(
                        dest, roots, threading.Event(), progress, excludes, fast=not args.standard,
                        stage=stage if stream else None, trace=emit if stream else None,
                        cache_dir=i18n.DATA_DIR, previous_db=args.prev,
                        phase=(lambda code: emit('phase', phase=code)) if stream else None,
                        force_python=args.python,
                    )
            summary = dict(
                files=files, bytes=size, skipped=skipped, seconds=time.perf_counter() - started,
                incremental=bool(info.get('incremental', False)),
            )
            if summary['incremental']:
                if info.get('hit_blocks') is not None:
                    summary['hit_blocks'] = info['hit_blocks']
                if info.get('changed_blocks') is not None:
                    summary['changed_blocks'] = info['changed_blocks']
            if preview_seconds is not None:
                summary['preview_seconds'] = preview_seconds
            emit('complete', **summary)
            print(json.dumps(summary))
            return 1 if skipped_roots else 0
        except (OSError, sqlite3.Error, KeyboardInterrupt) as exc:
            emit('interrupted' if isinstance(exc, KeyboardInterrupt) else 'error', detail=str(exc))
            raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, sqlite3.Error) as error:
        print(error, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
