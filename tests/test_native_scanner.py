import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import app as tarodisk_app
import cleaners
import engine
import i18n
import native_scanner
import projects
import verdict


class NativeScannerTests(unittest.TestCase):
    def test_differential_parity_python_vs_rust_all_rules(self):
        binary = native_scanner.find_binary()
        self.assertIsNotNone(binary, 'Expected compiled tarodisk-scanner.exe')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'scan_root'
            root.mkdir()
            fake_home = Path(tmp) / 'home'
            dl_dir = root / 'Downloads'
            appdata_dir = root / 'AppData'
            local_app = appdata_dir / 'Local'
            shader_dir = local_app / 'D3DSCache'
            pip_cache = local_app / 'pip' / 'Cache'
            prog_files = root / 'Program Files'
            prog_data = root / 'ProgramData'

            old_mtime = time.time() - 40 * 86400
            tmp_old_mtime = time.time() - 10 * 86400
            fresh_mtime = time.time() - 3600

            files_spec = [
                (root / 'docker' / 'data.vhdx', b'1234', fresh_mtime),
                (root / 'sub' / 'ext4.vhdx', b'12345', fresh_mtime),
                (root / 'vm' / 'disk.vmdk', b'12', fresh_mtime),
                (root / 'mail' / 'archive.pst', b'1', fresh_mtime),
                (root / 'mail' / 'cached.ost', b'2', fresh_mtime),
                (root / 'huggingface' / 'hub' / 'models--Qwen--Qwen2.5-7B' / 'model.safetensors', b'abc', fresh_mtime),
                (root / 'huggingface' / 'hub' / 'datasets--org--ds' / 'data.parquet', b'def', fresh_mtime),
                (root / '.ollama' / 'models' / 'blobs' / 'sha256-abc', b'gguf', fresh_mtime),
                (root / 'ComfyUI' / 'temp' / 'preview.png', b'png', fresh_mtime),
                (root / 'ComfyUI' / 'output' / 'render.png', b'png2', fresh_mtime),
                (root / 'ComfyUI' / 'models' / 'loras' / 'style.safetensors', b'lora', fresh_mtime),
                (root / '.lmstudio' / 'models' / 'q.gguf', b'llm', fresh_mtime),
                (root / 'SteamLibrary' / 'steamapps' / 'common' / 'EldenRing' / 'game.pak', b'pak', fresh_mtime),
                (root / 'Genshin Impact' / 'GenshinImpact_Data' / 'data.bin', b'gen', fresh_mtime),
                (root / 'MyIndie' / 'WindowsNoEditor' / 'Content' / 'Paks' / 'chunk.pak', b'indie', fresh_mtime),
                (root / 'pkg' / '__pycache__' / 'mod.cpython-312.pyc', b'pyc', fresh_mtime),
                (root / 'proj' / 'node_modules' / 'dep' / 'index.ts', b'ts', fresh_mtime),
                (prog_files / 'Vendor' / 'app.exe', b'exe', fresh_mtime),
                (prog_data / 'Vendor' / 'cfg.json', b'cfg', fresh_mtime),
                (local_app / 'AcmeApp' / 'state.db', b'db', fresh_mtime),
                (shader_dir / 'dx.bin', b'sh', fresh_mtime),
                (pip_cache / 'wheel.whl', b'wh', fresh_mtime),
                (root / 'crash' / 'app.dmp', b'dmp', fresh_mtime),
                (root / 'repo' / 'build' / 'out.dll', b'dll', fresh_mtime),
                (root / 'scratch' / 'stale.tmp', b'old', tmp_old_mtime),
                (root / 'scratch' / 'fresh.tmp', b'new', fresh_mtime),
                (root / 'scratch' / '~$lock.tmp', b'lck', tmp_old_mtime),
                (dl_dir / 'setup_old.exe', b'oldexe', old_mtime),
                (dl_dir / 'bundle_old.zip', b'oldzip', old_mtime),
                (dl_dir / 'setup_new.exe', b'newexe', fresh_mtime),
                (dl_dir / 'bundle_new.zip', b'newzip', fresh_mtime),
                (root / 'images' / 'ubuntu.iso', b'iso', fresh_mtime),
                (root / 'backups' / 'db.bak', b'bak', fresh_mtime),
                (root / 'OneDrive - Work' / 'clip.mp4', b'vid', fresh_mtime),
                (root / 'media' / 'photo.jpg', b'jpg', fresh_mtime),
                (root / 'media' / 'track.mp3', b'mp3', fresh_mtime),
                (root / 'media' / 'notes.ts', b'code', fresh_mtime),
                (root / 'repo' / '.gitignore', b'git', fresh_mtime),
                (root / 'excluded_dir' / 'secret.txt', b'skip', fresh_mtime),
                (root / '$Recycle.Bin' / 'trashed.bin', b'bin', fresh_mtime),
            ]
            for fpath, content, mt in files_spec:
                fpath.parent.mkdir(parents=True, exist_ok=True)
                fpath.write_bytes(content)
                os.utime(fpath, (mt, mt))

            fixed_now = time.time()
            env_patch = {
                'WINDIR': str(root / 'Windows'),
                'ProgramFiles': str(prog_files),
                'ProgramFiles(x86)': str(root / 'Program Files (x86)'),
                'ProgramW6432': str(prog_files),
                'ProgramData': str(prog_data),
                'LOCALAPPDATA': str(local_app),
                'USERPROFILE': str(fake_home),
            }

            try:
                for loc in ('en', 'zh-tw'):
                    i18n.init(loc)
                    with (patch.dict(os.environ, env_patch, clear=False),
                          patch.object(verdict.Path, 'home', return_value=fake_home),
                          patch.object(verdict.windows, 'downloads_folder', return_value=str(dl_dir)),
                          patch.object(verdict.cleaners, 'configured_paths', return_value=[str(shader_dir)]),
                          patch.object(verdict.cleaners, 'resolve',
                                       side_effect=lambda tgt: [(str(pip_cache), None)] if tgt.key == 'pip' else [])):
                        py_db = Path(tmp) / f'py-{loc}.sqlite'
                        rs_db = Path(tmp) / f'rs-{loc}.sqlite'

                        real_judge_init = verdict.Judge.__init__

                        def frozen_init(self_j):
                            real_judge_init(self_j)
                            self_j.now = fixed_now
                            self_j.now_ns = int(fixed_now * 1_000_000_000)

                        with patch.object(verdict.Judge, '__init__', frozen_init):
                            exclusions = [str(root / 'excluded_dir')]
                            py_res = engine.scan_to_file(
                                py_db, [root], threading.Event(), lambda *_: None, exclusions,
                                fast=False, force_python=True,
                            )
                            rs_res = engine.scan_to_file(
                                rs_db, [root], threading.Event(), lambda *_: None, exclusions,
                                fast=False, force_python=False,
                            )

                        self.assertEqual(py_res[:3], rs_res[:3], f'Summary mismatch in locale {loc}')

                        with closing(sqlite3.connect(py_db)) as cp, closing(sqlite3.connect(rs_db)) as cr:
                            self.assertTrue(engine.is_normalized(cp))
                            self.assertTrue(engine.is_normalized(cr))
                            self.assertGreater(cr.execute('SELECT count(*) FROM strings').fetchone()[0], 0)
                            self.assertGreater(cr.execute('SELECT count(*) FROM folders_raw').fetchone()[0], 0)
                            py_files = cp.execute(
                                'SELECT path, folder, name, ext, kind, what, advice, reason, size FROM files ORDER BY path'
                            ).fetchall()
                            rs_files = cr.execute(
                                'SELECT path, folder, name, ext, kind, what, advice, reason, size FROM files ORDER BY path'
                            ).fetchall()
                            self.assertEqual(py_files, rs_files, f'File classification parity mismatch in {loc}')

                            py_folders = cp.execute(
                                'SELECT path, parent, size, count FROM folders ORDER BY path'
                            ).fetchall()
                            rs_folders = cr.execute(
                                'SELECT path, parent, size, count FROM folders ORDER BY path'
                            ).fetchall()
                            self.assertEqual(py_folders, rs_folders, f'Folder totals parity mismatch in {loc}')

                            py_issues = cp.execute('SELECT path, reason FROM issues ORDER BY path').fetchall()
                            rs_issues = cr.execute('SELECT path, reason FROM issues ORDER BY path').fetchall()
                            self.assertEqual(py_issues, rs_issues, f'Issues parity mismatch in {loc}')
            finally:
                i18n.init()

    def test_instant_preview_and_cancel_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'data'
            (root / 'a').mkdir(parents=True)
            (root / 'b').mkdir()
            (root / 'a' / 'big.bin').write_bytes(b'x' * 1024)
            (root / 'b' / 'old.dmp').write_bytes(b'y' * 256)
            (root / '$Recycle.Bin').mkdir()
            (root / '$Recycle.Bin' / 'gone.bin').write_bytes(b'z')

            dest = Path(tmp) / 'full.sqlite'
            preview = Path(tmp) / 'preview.sqlite'
            previews = []

            def on_preview(payload):
                previews.append(payload)
                self.assertTrue(Path(payload['preview_db']).is_file())
                with closing(sqlite3.connect(payload['preview_db'])) as conn:
                    folders = conn.execute('SELECT path, size, count FROM folders ORDER BY path').fetchall()
                    self.assertEqual(len(folders), 3)

            cnt, total, skipped, info = engine.scan_to_file(
                dest, [root], threading.Event(), lambda *_: None,
                fast=False, preview_db=preview, on_preview=on_preview,
            )
            self.assertEqual((cnt, total, skipped), (2, 1280, 1))
            self.assertEqual(len(previews), 1)
            stats = previews[0]['stats']
            self.assertEqual(stats['count'], 2)
            self.assertEqual(stats['total'], 1280)
            with closing(sqlite3.connect(dest)) as conn:
                self.assertEqual(conn.execute('SELECT count(*), sum(size) FROM files').fetchone(), (2, 1280))
                final_green = conn.execute("SELECT coalesce(sum(size), 0) FROM files WHERE advice='green'").fetchone()[0]
                self.assertEqual(stats['green_bytes'], final_green)
                self.assertEqual(conn.execute("SELECT journal_mode FROM pragma_journal_mode").fetchone()[0].lower(), 'delete')

    def test_preview_deep_file_preserves_folder_ancestors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'deep_root'
            deep = root / 'l1' / 'l2' / 'l3' / 'l4' / 'l5' / 'l6'
            deep.mkdir(parents=True)
            (deep / 'tiny.log').write_bytes(b'hello')
            dest = Path(tmp) / 'full.sqlite'
            preview = Path(tmp) / 'preview.sqlite'
            checked = []

            def on_preview(payload):
                with closing(sqlite3.connect(payload['preview_db'])) as conn:
                    self.assertTrue(engine.is_normalized(conn))
                    nulls = conn.execute(
                        'SELECT count(*) FROM files WHERE path IS NULL OR folder IS NULL OR what IS NULL OR reason IS NULL'
                    ).fetchone()[0]
                    rows = conn.execute('SELECT path, name FROM files').fetchall()
                    checked.append((nulls, rows))

            engine.scan_to_file(
                dest, [root], threading.Event(), lambda *_: None,
                fast=False, preview_db=preview, on_preview=on_preview,
            )
            self.assertEqual(len(checked), 1)
            self.assertEqual(checked[0][0], 0)
            self.assertEqual(checked[0][1][0][1], 'tiny.log')
            self.assertTrue(checked[0][1][0][0].endswith('\\tiny.log'))

    def test_cancel_cleans_up_partial_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'tree'
            root.mkdir()
            for i in range(100):
                (root / f'f{i}.txt').write_bytes(b'abc')
            dest = Path(tmp) / 'cancelled.sqlite'
            cancel = threading.Event()
            cancel.set()
            cnt, total, skipped, info = engine.scan_to_file(
                dest, [root], cancel, lambda *_: None, fast=False,
            )
            self.assertTrue(info.get('cancelled'))
            self.assertEqual((cnt, total, skipped), (0, 0, 0))
            self.assertFalse(dest.exists())

    def test_remove_database_deletes_seal(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'scan-123.sqlite'
            seal = Path(tmp) / 'scan-123.sqlite.seal'
            wal = Path(tmp) / 'scan-123.sqlite-wal'
            for p in (db, seal, wal):
                p.write_bytes(b'test')
            tarodisk_app.remove_database(db)
            for p in (db, seal, wal):
                self.assertFalse(p.exists())

    def test_app_smoke_test_and_delete_journal_mode(self):
        import subprocess
        import sys
        res = subprocess.run([sys.executable, 'app.py', '--smoke-test'], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'd'
            root.mkdir()
            (root / 'f.bin').write_bytes(b'12345')
            db = Path(tmp) / 'scan-999.sqlite'
            engine.scan_to_file(db, [root], threading.Event(), lambda *_: None, fast=False)
            with closing(engine.connect(db.as_uri() + '?mode=rw')) as conn:
                mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
                self.assertEqual(mode.lower(), 'delete')

    def test_measure_dirs_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'cache_root'
            sub_excl = root / 'keep_out'
            sub_empty = root / 'empty_dir'
            sub_nested = root / 'sub' / 'deep'
            sub_excl.mkdir(parents=True)
            sub_empty.mkdir(parents=True)
            sub_nested.mkdir(parents=True)

            old_file = root / 'old.tmp'
            fresh_file = sub_nested / 'fresh.bin'
            excl_file = sub_excl / 'ignored.dat'
            old_file.write_bytes(b'a' * 500)
            fresh_file.write_bytes(b'b' * 700)
            excl_file.write_bytes(b'c' * 999)

            old_ns = int((time.time() - 10 * 86400) * 1e9)
            os.utime(old_file, ns=(old_ns, old_ns))

            t_all = cleaners.Target('t_all', 'windows', (str(root),), cleaners.SAFE, min_age_days=0)
            t_old = cleaners.Target('t_old', 'windows', (str(root),), cleaners.SAFE, min_age_days=5)
            cancel = threading.Event()
            excluded = (str(sub_excl),)

            py_all = cleaners.measure(t_all, cancel, excluded=excluded)
            py_old = cleaners.measure(t_old, cancel, excluded=excluded)
            rs_map = cleaners.measure_batch([t_all, t_old], cancel, excluded=excluded)

            self.assertEqual((rs_map['t_all'].size, rs_map['t_all'].files, rs_map['t_all'].eligible),
                             (py_all.size, py_all.files, py_all.eligible))
            self.assertEqual((rs_map['t_old'].size, rs_map['t_old'].files, rs_map['t_old'].eligible),
                             (py_old.size, py_old.files, py_old.eligible))
            self.assertEqual((py_all.size, py_all.files, py_all.eligible), (1200, 2, 1200))
            self.assertEqual((py_old.size, py_old.files, py_old.eligible), (1200, 2, 500))

    def test_scan_projects_parity(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'workspace'
            node_proj = root / 'web-app'
            (node_proj / 'node_modules' / 'pkg').mkdir(parents=True)
            (node_proj / '.next' / 'cache').mkdir(parents=True)
            (node_proj / 'package.json').write_text('{}', encoding='utf-8')
            (node_proj / 'node_modules' / 'pkg' / 'index.js').write_bytes(b'x' * 300)
            (node_proj / '.next' / 'cache' / 'a.bin').write_bytes(b'y' * 150)

            rust_proj = root / 'rust-cli'
            (rust_proj / 'target' / 'debug').mkdir(parents=True)
            (rust_proj / 'Cargo.toml').write_text('[package]', encoding='utf-8')
            (rust_proj / 'target' / 'debug' / 'app.exe').write_bytes(b'z' * 800)

            py_proj = root / 'py-svc'
            (py_proj / '.venv' / 'Lib').mkdir(parents=True)
            (py_proj / '__pycache__').mkdir(parents=True)
            (py_proj / '.venv' / 'pyvenv.cfg').write_text('home = C:\\Py', encoding='utf-8')
            (py_proj / '.venv' / 'Lib' / 'mod.py').write_bytes(b'p' * 400)
            (py_proj / '__pycache__' / 'a.pyc').write_bytes(b'q' * 80)

            cmake_proj = root / 'cpp-lib'
            (cmake_proj / 'build').mkdir(parents=True)
            (cmake_proj / 'CMakeLists.txt').write_text('project(cpp)', encoding='utf-8')
            (cmake_proj / 'build' / 'CMakeCache.txt').write_text('x', encoding='utf-8')
            (cmake_proj / 'build' / 'out.obj').write_bytes(b'c' * 250)

            php_proj = root / 'php-site'
            (php_proj / 'vendor' / 'lib').mkdir(parents=True)
            (php_proj / 'composer.json').write_text('{}', encoding='utf-8')
            (php_proj / 'vendor' / 'lib' / 'a.php').write_bytes(b'h' * 120)

            # Package manager store under .npm must be skipped entirely
            ignored = root / '.npm' / 'cache-pkg'
            (ignored / 'node_modules').mkdir(parents=True)
            (ignored / 'package.json').write_text('{}', encoding='utf-8')
            (ignored / 'node_modules' / 'x.js').write_bytes(b'n' * 999)

            old_ns = int((time.time() - 15 * 86400) * 1e9)
            os.utime(rust_proj / 'Cargo.toml', ns=(old_ns, old_ns))

            cancel = threading.Event()
            py_items, rs_items = [], []
            projects.find(str(root), cancel, py_items.append, lambda *_: None, force_python=True)
            projects.find(str(root), cancel, rs_items.append, lambda *_: None, force_python=False)

            norm = lambda items: sorted(
                (a.path, a.project, a.stack, a.label, a.size, a.files, a.idle_days, a.rebuild, a.heavy)
                for a in items
            )
            self.assertEqual(len(py_items), 7)
            self.assertEqual(norm(rs_items), norm(py_items))
