"""Bridge to the native Rust scanner executable (tarodisk-scanner.exe)."""

import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

try:
    from blake3 import blake3 as _blake3
except ImportError:
    _blake3 = None

import i18n
import verdict
from i18n import t

NO_WINDOW = 0x08000000 if os.name == 'nt' else 0


class NativeScannerUnavailable(RuntimeError):
    """Raised when the compiled tarodisk-scanner executable is not present."""


def find_binary() -> Path | None:
    """Locate tarodisk-scanner.exe in the frozen bundle or dev cargo output."""
    bundled = i18n.resource_path('tarodisk-scanner.exe')
    if bundled.is_file():
        return bundled
    dev = i18n.resource_path('native', 'tarodisk-scanner', 'target', 'release', 'tarodisk-scanner.exe')
    if dev.is_file():
        return dev
    return None


def _hash_canonical(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    if _blake3 is not None:
        return _blake3(raw).hexdigest()
    return hashlib.sha256(raw).hexdigest()


def build_config(
    roots,
    destination,
    exclusions=(),
    *,
    fast=True,
    preview_db=None,
    previous_db=None,
    trace=False,
    conflict_trace=False,
    schema_version=5,
    policy=None,
):
    """Build the JSON configuration consumed by tarodisk-scanner.exe."""
    judge = policy or verdict.Judge()
    policy_cfg = judge.export_config()
    locale = i18n.active_locale()
    config_hash = _hash_canonical({
        'rules_version': verdict.RULES_VERSION,
        'schema_version': schema_version,
        'locale': locale,
        'policy': policy_cfg,
    })

    engine_strings = {
        'win_managed': t('engine.skip.windows_managed'),
        'link_dir': t('engine.link.dir'),
        'link_file': t('engine.link.file'),
        'link_with_target_tpl': t('engine.link.with_target', kind='{kind}', target='{target}'),
        'link_no_target_tpl': t('engine.link.no_target', kind='{kind}'),
        'link_cloud': t('engine.link.cloud'),
        'err_need_dir': t('engine.err.need_dir'),
        'err_skip_parent_tpl': t('engine.err.skip_parent', path='{path}'),
        'err_skip_item_tpl': t('engine.err.skip_item', path='{path}'),
        'conflict_skipped': t('ntfs.err.conflict_skipped'),
        'changed_since_scan': t('engine.err.changed_since_scan'),
        'method_standard': t('engine.method.standard'),
        'method_mft_opening': t('engine.method.mft_opening'),
        'method_mft_fast': t('engine.method.mft_fast'),
        'method_mft_admin': t('engine.method.mft_admin'),
        'method_mft_ntfs_only': t('engine.method.mft_ntfs_only'),
        'method_mft_read_err_tpl': t('engine.method.mft_read_err', err='{err}'),
        'method_standard_reason_tpl': t('engine.method.standard_reason', reason='{reason}'),
        'ntfs_local_only': t('ntfs.err.local_only'),
        'ntfs_non_ntfs_tpl': t('ntfs.err.non_ntfs', fs='{fs}'),
        'ntfs_need_31': t('ntfs.err.need_31'),
        'ntfs_out_of_range': t('ntfs.err.out_of_range'),
        'ntfs_bad_range': t('ntfs.err.bad_range'),
        'ntfs_short_read': t('ntfs.err.short_read'),
        'ntfs_bad_magic': t('ntfs.err.bad_magic'),
        'ntfs_bad_usa': t('ntfs.err.bad_usa'),
        'ntfs_bad_stride': t('ntfs.err.bad_stride'),
        'ntfs_inconsistent': t('ntfs.err.inconsistent'),
        'ntfs_bad_attr_bounds': t('ntfs.err.bad_attr_bounds'),
        'ntfs_bad_attr_header': t('ntfs.err.bad_attr_header'),
        'ntfs_bad_attr_len': t('ntfs.err.bad_attr_len'),
        'ntfs_no_attr_end': t('ntfs.err.no_attr_end'),
        'ntfs_bad_resident': t('ntfs.err.bad_resident'),
        'ntfs_bad_data_form': t('ntfs.err.bad_data_form'),
        'ntfs_bad_data_start': t('ntfs.err.bad_data_start'),
        'ntfs_bad_data_layout': t('ntfs.err.bad_data_layout'),
        'ntfs_data_oob': t('ntfs.err.data_oob'),
        'ntfs_need_extents': t('ntfs.err.need_extents'),
        'ntfs_no_data': t('ntfs.err.no_data'),
        'ntfs_no_seq': t('ntfs.err.no_seq'),
        'ntfs_bad_times': t('ntfs.err.bad_times'),
        'ntfs_bad_name': t('ntfs.err.bad_name'),
        'ntfs_bad_size': t('ntfs.err.bad_size'),
        'ntfs_overlap': t('ntfs.err.overlap'),
        'ntfs_missing_times': t('ntfs.err.missing_times'),
        'ntfs_unsafe_name': t('ntfs.err.unsafe_name'),
        'ntfs_no_root': t('ntfs.err.no_root'),
        'ntfs_incomplete': t('ntfs.err.incomplete'),
        'ntfs_ext_mismatch': t('ntfs.err.ext_mismatch'),
    }

    return {
        'roots': [os.path.abspath(str(r)) for r in roots],
        'exclusions': [os.path.abspath(str(p)) for p in exclusions],
        'destination': str(destination),
        'preview_db': str(preview_db) if preview_db else None,
        'previous_db': str(previous_db) if previous_db else None,
        'fast': bool(fast),
        'now_ns': int(judge.now_ns),
        'rules_version': verdict.RULES_VERSION,
        'schema_version': int(schema_version),
        'locale': locale,
        'config_hash': config_hash,
        'trace': bool(trace),
        'conflict_trace': bool(conflict_trace),
        'policy': policy_cfg,
        'strings': engine_strings,
    }


def run_native_scan(
    config: dict,
    cancel: threading.Event,
    progress,
    *,
    binary: Path | None = None,
    stage=None,
    phase=None,
    trace=None,
    conflict_trace=None,
    on_preview=None,
):
    """Execute tarodisk-scanner.exe and dispatch streaming events back to Python."""
    exe = binary or find_binary()
    if exe is None or not Path(exe).is_file():
        raise NativeScannerUnavailable('tarodisk-scanner.exe not found')

    cfg_path = None
    done_event = threading.Event()
    proc = None
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', suffix='.json', prefix='tarodisk-cfg-', delete=False
        ) as handle:
            cfg_path = Path(handle.name)
            json.dump(config, handle, ensure_ascii=False)

        with subprocess.Popen(
            [str(exe), '--config', str(cfg_path), '--watch-stdin-eof'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            creationflags=NO_WINDOW,
        ) as proc:
            def watch_cancel():
                while not done_event.is_set():
                    if cancel.wait(timeout=0.05):
                        try:
                            if proc.stdin is not None and not proc.stdin.closed:
                                proc.stdin.write('cancel\n')
                                proc.stdin.flush()
                        except OSError:
                            pass
                        return

            watcher = threading.Thread(target=watch_cancel, daemon=True)
            watcher.start()

            complete_payload = None
            was_cancelled = False
            error_detail = None

            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                ev = obj.get('event')
                if ev == 'stage':
                    if stage:
                        stage(obj.get('root', ''), obj.get('message', ''), bool(obj.get('selected', False)))
                elif ev == 'mft_progress':
                    if stage:
                        msg = t('engine.method.mft_progress', done=obj.get('done', 0), estimated=obj.get('estimated', 0))
                        stage(obj.get('root', ''), msg, False)
                elif ev == 'phase':
                    if phase:
                        phase(obj.get('phase', ''))
                elif ev == 'progress':
                    if progress:
                        progress(obj.get('files', 0), obj.get('bytes', 0), obj.get('skipped', 0), obj.get('path', ''))
                elif ev == 'preview_ready':
                    if on_preview:
                        on_preview(obj)
                elif ev in ('mft_name_conflict', 'mft_name_resolution'):
                    if conflict_trace:
                        fields = {k: v for k, v in obj.items() if k != 'event'}
                        conflict_trace(ev, **fields)
                elif ev in (
                    'root_start', 'root_done', 'root_skipped', 'method',
                    'mft_attempt', 'mft_cache', 'incremental_fallback', 'incremental_timing',
                    'sqlite_indexes', 'commit', 'folder_totals',
                ):
                    if trace:
                        fields = {k: v for k, v in obj.items() if k != 'event'}
                        trace(ev, **fields)
                elif ev == 'complete':
                    complete_payload = obj
                elif ev == 'cancelled':
                    was_cancelled = True
                elif ev == 'error':
                    error_detail = obj.get('detail', 'Native scanner failed')

            stderr_text = proc.stderr.read().strip() if proc.stderr is not None else ''
            rc = proc.wait()
            done_event.set()
            watcher.join(timeout=0.5)

        if cancel.is_set() or was_cancelled or rc == 2:
            return 0, 0, 0, {'cancelled': True, 'methods': {}}
        if rc != 0 or complete_payload is None:
            raise OSError(error_detail or stderr_text or f'tarodisk-scanner exited with code {rc}')

        return (
            int(complete_payload.get('files', 0)),
            int(complete_payload.get('bytes', 0)),
            int(complete_payload.get('skipped', 0)),
            {
                'methods': complete_payload.get('methods', {}),
                'incremental': bool(complete_payload.get('incremental', False)),
                'hit_blocks': complete_payload.get('hit_blocks'),
                'changed_blocks': complete_payload.get('changed_blocks'),
                'seconds': complete_payload.get('seconds'),
                'cancelled': False,
            },
        )
    finally:
        done_event.set()
        if cfg_path is not None:
            try:
                cfg_path.unlink(missing_ok=True)
            except OSError:
                pass


def _run_tool_jsonl(flag: str, payload: dict, cancel: threading.Event, on_event) -> bool:
    """Spawn tarodisk-scanner.exe with a lightweight JSON config and stream parsed JSONL events."""
    exe = find_binary()
    if exe is None or not Path(exe).is_file():
        return False

    cfg_path = None
    done_event = threading.Event()
    try:
        with tempfile.NamedTemporaryFile(
            mode='w', encoding='utf-8', suffix='.json', prefix='tarodisk-tool-', delete=False
        ) as handle:
            cfg_path = Path(handle.name)
            write_payload = dict(payload)
            if 'exclusions' in write_payload:
                write_payload['exclusions'] = [*write_payload['exclusions'], str(cfg_path)]
            json.dump(write_payload, handle, ensure_ascii=False)

        with subprocess.Popen(
            [str(exe), flag, str(cfg_path), '--watch-stdin-eof'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding='utf-8',
            creationflags=NO_WINDOW,
        ) as proc:
            def watch_cancel():
                while not done_event.is_set():
                    if cancel.wait(timeout=0.05):
                        try:
                            if proc.stdin is not None and not proc.stdin.closed:
                                proc.stdin.write('cancel\n')
                                proc.stdin.flush()
                        except OSError:
                            pass
                        return

            watcher = threading.Thread(target=watch_cancel, daemon=True)
            watcher.start()
            saw_complete = False
            was_cancelled = False
            assert proc.stdout is not None
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                ev = obj.get('event')
                if ev == 'complete':
                    saw_complete = True
                elif ev == 'cancelled':
                    was_cancelled = True
                else:
                    on_event(obj)

            rc = proc.wait()
            done_event.set()
            watcher.join(timeout=0.5)
            return saw_complete or was_cancelled or cancel.is_set() or rc in (0, 2)
    except OSError:
        return False
    finally:
        done_event.set()
        if cfg_path is not None:
            try:
                cfg_path.unlink(missing_ok=True)
            except OSError:
                pass


def run_measure_dirs(
    tasks: list[dict],
    exclusions: tuple | list,
    cancel: threading.Event,
    on_measured=None,
) -> dict[str, tuple[int, int, int]] | None:
    """Measure multiple directory target groups in parallel via native Rust."""
    results: dict[str, tuple[int, int, int]] = {}
    payload = {
        'tasks': tasks,
        'exclusions': [os.path.abspath(str(p)) for p in exclusions],
    }

    def handle(obj):
        if obj.get('event') == 'measured':
            tid = str(obj.get('id', ''))
            triple = (int(obj.get('size', 0)), int(obj.get('files', 0)), int(obj.get('eligible', 0)))
            results[tid] = triple
            if on_measured is not None:
                on_measured(tid, triple)

    if not _run_tool_jsonl('--measure-dirs', payload, cancel, handle):
        return None
    return results


def run_scan_projects(
    roots: list[str],
    exclusions: tuple | list,
    cancel: threading.Event,
    on_artifact,
    on_progress=None,
) -> bool:
    """Scan project roots for rebuildable artifacts in parallel via native Rust."""
    payload = {
        'roots': [os.path.abspath(str(r)) for r in roots],
        'exclusions': [os.path.abspath(str(p)) for p in exclusions],
        'now_secs': time.time(),
    }

    def handle(obj):
        ev = obj.get('event')
        if ev == 'artifact':
            on_artifact(obj)
        elif ev == 'progress' and on_progress is not None:
            on_progress(str(obj.get('path', '')))

    return _run_tool_jsonl('--scan-projects', payload, cancel, handle)
