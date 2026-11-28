"""Recycle ComfyUI models that no workflow names, checking every workflow again first.

The list on screen may be days old, so nothing is removed on its word alone.
"""

import os
import sqlite3
import stat

import comfy
import engine
import windows
from i18n import t


def fresh_audit(model_roots, workflow_roots, cancel, accepted_issues):
    """Audit again and return {path: (status, size)} for the model files found now."""
    if not model_roots or not workflow_roots:
        raise OSError(t('comfy.clean.err_scope'))
    for root in (*model_roots, *workflow_roots):
        if not os.path.isdir(root):
            # An unplugged drive or moved folder may hold the only workflow that uses a model.
            raise OSError(t('comfy.clean.err_root', path=root))
    connection = sqlite3.connect(':memory:')
    try:
        _, _, _, issues, examples = comfy.audit(connection, model_roots, workflow_roots, cancel)
        if issues > accepted_issues:
            detail = '\n'.join(f'{path}: {error}' for path, error in examples[:5])
            raise OSError(t('comfy.clean.err_unreadable', count=issues, detail=detail))
        return {os.path.normcase(path): (status, size) for path, status, size in connection.execute(
            'SELECT path, status, size FROM models WHERE status <> ?', (comfy.STATUS_MISSING,))}
    finally:
        connection.close()


def recycle_unused(rows, model_roots, workflow_roots, hwnd, cancel, accepted_issues, cleanup, progress):
    """Recycle each row still unused. Returns (removed rows, error texts).

    rows are mappings with path and size. accepted_issues is the number of unreadable items the user
    saw in the audit; more than that means something new could not be checked, so nothing is removed.
    """
    current = fresh_audit(model_roots, workflow_roots, cancel, accepted_issues)
    removed, errors = [], []
    for index, row in enumerate(rows):
        if cancel.is_set():
            errors.extend(t('dialog.stopped_suffix', path=entry['path']) for entry in rows[index:])
            break
        path = row['path']
        cleanup.start(index)
        progress(index + 1, len(rows), path)
        try:
            status, size = current.get(os.path.normcase(path), (None, None))
            if status != comfy.STATUS_UNUSED:
                raise OSError(t('comfy.clean.err_not_unused'))
            meta = engine.checked_stat(path, parents=True)
            if not stat.S_ISREG(meta.st_mode) or meta.st_size != size or size != row['size']:
                raise OSError(t('engine.err.changed_since_scan'))
            if meta.st_nlink != 1:
                raise OSError(t('comfy.clean.err_hardlink'))
            windows.recycle(path, hwnd)
            removed.append(row)
            cleanup.finish(index, size, ())
        except OSError as error:
            detail = f'{path}\n{error}'
            errors.append(detail)
            cleanup.finish(index, 0, (detail,))
    return removed, errors
