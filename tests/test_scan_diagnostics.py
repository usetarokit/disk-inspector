import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import scan_cli


class ScanDiagnosticsTests(unittest.TestCase):
    def test_cli_uses_isolated_database_and_optional_trace(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = root / 'user-data'
            data.mkdir()
            marker = data / 'last-scan.json'
            marker.write_bytes(b'previous scan')
            (root / 'sample.txt').write_bytes(b'abc')
            log = root / 'details.jsonl'
            results = []
            for args in ([], ['--log', str(log)]):
                output = io.StringIO()
                with (patch.object(scan_cli.i18n, 'DATA_DIR', data),
                      patch.object(sys, 'argv', ['scan_cli.py', str(root), *args]),
                      redirect_stdout(output)):
                    self.assertEqual(scan_cli.main(), 0)
                results.append(json.loads(output.getvalue()))
            for result in results:
                self.assertEqual((result['files'], result['bytes']), (1, 3))
            self.assertEqual(list(data.iterdir()), [marker])
            self.assertEqual(marker.read_bytes(), b'previous scan')
            events = [json.loads(line) for line in log.read_text(encoding='utf-8').splitlines()]
            by_event = {row['event']: row for row in events}
            self.assertEqual(by_event['method']['method'], 'directory')
            self.assertEqual(by_event['root_done']['file_insert_batches'], 1)
            self.assertIn('sqlite_indexes', by_event)
            self.assertEqual(events[-1]['event'], 'complete')
            with (patch.object(sys, 'argv', ['scan_cli.py', str(root), '--log', str(log)]),
                  self.assertRaises(FileExistsError)):
                scan_cli.main()

    def test_mft_reader_reports_real_bytes_and_keeps_same_inventory(self):
        from contextlib import closing, nullcontext
        import struct
        import threading
        import ntfs

        # A minimal NTFS fixture with one MFT extent, the root, and one named file.
        def record(flags, used):
            raw = bytearray(1024)
            raw[:4] = b'FILE'
            struct.pack_into('<HH', raw, 4, 48, 3)
            struct.pack_into('<H', raw, 16, 1)
            struct.pack_into('<HHI', raw, 20, 56, flags, used)
            struct.pack_into('<I', raw, used - 4, 0xffffffff)
            return raw

        table = bytearray(17 * 1024)
        header = record(1, 132)
        struct.pack_into('<IIB', header, 56, 0x80, 72, 1)
        struct.pack_into('<QQH', header, 72, 0, 33, 64)
        header[120:124] = bytes([0x11, 34, 1, 0])
        table[:1024] = header
        table[5 * 1024:6 * 1024] = record(3, 60)
        file = record(1, 260)
        for offset, kind, size in ((56, 0x10, 64), (120, 0x30, 104), (224, 0x80, 32)):
            struct.pack_into('<II', file, offset, kind, size)
            struct.pack_into('<IH', file, offset + 16, size - 24, 24)
        struct.pack_into('<Q', file, 144, (1 << 48) | 5)
        file[208] = 4
        file[210:218] = 'demo'.encode('utf-16-le')
        table[16 * 1024:] = file
        reader = (lambda offset, size: table[offset - 512:offset - 512 + size],
                  512, 512, 1024, len(table), 1, 100)
        events = []
        def observe(event, **fields):
            events.append((event, fields))

        for trace in (None, observe):
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
                index = ntfs.open_index('C:\\', threading.Event(), lambda *_: None, trace=trace)
            self.assertEqual([(entry.name, entry.metadata.st_size) for entry in index.scandir('C:\\')],
                             [('demo', 8)])
        self.assertEqual(len(events), 1)
        event, fields = events[0]
        self.assertEqual(event, 'mft_attempt')
        self.assertEqual(fields['read_bytes'], len(table) + 1024)
        self.assertGreaterEqual(fields['seconds'], fields['read_seconds'])

        # The same name now appears under two record references in one live scan.
        table.extend(file)
        table.extend(bytearray(1024))
        struct.pack_into('<Q', table, 80, 37)
        table[121] = 38
        reader = (reader[0], 512, 512, 1024, len(table), 1, 100)
        with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
            index = ntfs.open_index('C:\\', threading.Event(), lambda *_: None, trace=observe)
        item, = index.scandir('C:\\')
        from types import SimpleNamespace
        import stat
        parent = SimpleNamespace(st_ino=(1 << 48) | 5)
        reused = SimpleNamespace(st_ino=(2 << 48) | 17)
        for replies, outcome in (
            ([parent, SimpleNamespace(st_ino=(1 << 48) | 16)], 'matched'),
            ([parent, SimpleNamespace(st_ino=(1 << 48) | 17)], 'matched'),
            ([parent, reused], 'replaced'), ([parent, FileNotFoundError()], 'missing'),
            ([reused], 'parent_changed'),
        ):
            with patch.object(ntfs.os, 'lstat', side_effect=replies), self.assertRaises(OSError):
                item.stat(follow_symlinks=False)
            self.assertEqual(events[-1][0], 'mft_name_resolution')
            self.assertEqual(events[-1][1]['outcome'], outcome)
            self.assertEqual(events[-1][1]['action'], 'skip')

        # Use the engine's UI-style callback, with detailed tracing disabled.
        # Keep a normal sibling and omit both claimants from the SQLite inventory.
        table[18 * 1024:] = file
        table[18 * 1024 + 210:18 * 1024 + 218] = 'safe'.encode('utf-16-le')
        from contextlib import closing
        import engine
        with (closing(engine.connect(':memory:')) as connection,
              patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)),
              patch.object(engine, '_walk_parallel', side_effect=AssertionError('unexpected fallback'))):
            engine.scan(connection, ['C:\\'], threading.Event(), lambda *_: None, fast=True,
                        conflict_trace=observe)
            self.assertEqual([row[0] for row in connection.execute('SELECT name FROM files')], ['safe'])
            self.assertEqual(connection.execute('SELECT count(*) FROM issues').fetchone()[0], 1)
        self.assertEqual(events[-1][0], 'mft_name_resolution')

        struct.pack_into('<I', table, 18 * 1024 + 112, 0x40000)
        struct.pack_into('<I', table, 18 * 1024 + 224, 0xE0)
        with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
            index = ntfs.open_index('C:\\', threading.Event(), lambda *_: None)
        safe = next(entry for entry in index.scandir('C:\\') if entry.name == 'safe')
        with patch.object(ntfs.os, 'lstat', side_effect=AssertionError('unexpected disk access')):
            self.assertFalse(safe.stat().st_file_attributes & 0x40000)

        live = SimpleNamespace(st_ino=123, st_mode=stat.S_IFDIR, st_file_attributes=0x10)
        meta = ntfs.EntryMeta(stat.S_IFDIR, 0, 0, 0, 0x40000)
        index = ntfs.Index('root', 5, {5: {'folder': (123, meta)}}, {}, None)
        item, = index.scandir('root')
        with patch.object(ntfs.os, 'lstat', return_value=live):
            self.assertIs(item.stat(follow_symlinks=False), live)
        self.assertEqual(index.directories[item.path], 123)
        with patch.object(ntfs.os, 'lstat', return_value=reused), self.assertRaises(OSError):
            item.stat(follow_symlinks=False)

    def test_mft_block_cache_roundtrip_alignment_invalidation_and_recovery(self):
        from contextlib import closing, nullcontext
        import sqlite3
        import struct
        import threading
        import ntfs
        import mft_cache

        def base_record(flags, used):
            raw = bytearray(1024)
            raw[:4] = b'FILE'
            struct.pack_into('<HH', raw, 4, 48, 3)
            struct.pack_into('<H', raw, 16, 1)
            struct.pack_into('<HHI', raw, 20, 56, flags, used)
            raw[48:50] = b'\x01\x00'
            raw[510:512] = b'\x01\x00'
            raw[1022:1024] = b'\x01\x00'
            struct.pack_into('<I', raw, used - 4, 0xffffffff)
            return raw

        def make_entry(name, *, parent_idx=5, flags=1, size=12, dos_alias=None,
                       split=False, has_ea=False, reparse_tag=None, base_ref=0):
            # Layout: 0x10(64) + 0x30(long) + [0x30(dos)] + [0x20(32)] + [0x80(32)] + [0xC0(32)] + [0xE0(32)]
            raw = bytearray(1024)
            raw[:4] = b'FILE'
            struct.pack_into('<HH', raw, 4, 48, 3)
            struct.pack_into('<H', raw, 16, 1)
            struct.pack_into('<Q', raw, 32, base_ref)
            raw[48:50] = b'\x01\x00'
            raw[510:512] = b'\x01\x00'
            raw[1022:1024] = b'\x01\x00'
            pos = 56
            if base_ref == 0:
                struct.pack_into('<II', raw, pos, 0x10, 64)
                struct.pack_into('<IH', raw, pos + 16, 36, 24)
                struct.pack_into('<QQ', raw, pos + 24, 130000000000000000, 130000000000000000)
                struct.pack_into('<I', raw, pos + 56, 0x20 if (flags & 2) == 0 else 0x10)
                pos += 64
            if split:
                struct.pack_into('<II', raw, pos, 0x20, 32)
                struct.pack_into('<IH', raw, pos + 16, 8, 24)
                pos += 32
            for ns, text in ((1, name), *(((2, dos_alias),) if dos_alias else ())):
                enc = text.encode('utf-16-le')
                alen = (24 + 66 + len(enc) + 7) & ~7
                struct.pack_into('<II', raw, pos, 0x30, alen)
                struct.pack_into('<IH', raw, pos + 16, 66 + len(enc), 24)
                struct.pack_into('<Q', raw, pos + 24, (1 << 48) | parent_idx)
                raw[pos + 24 + 64] = len(text)
                raw[pos + 24 + 65] = ns
                raw[pos + 24 + 66:pos + 24 + 66 + len(enc)] = enc
                pos += alen
            if base_ref == 0 and (flags & 2) == 0:
                alen = (24 + size + 7) & ~7
                struct.pack_into('<II', raw, pos, 0x80, alen)
                struct.pack_into('<IH', raw, pos + 16, size, 24)
                pos += alen
            if reparse_tag is not None:
                struct.pack_into('<II', raw, pos, 0xC0, 32)
                struct.pack_into('<IH', raw, pos + 16, 4, 24)
                struct.pack_into('<I', raw, pos + 24, reparse_tag)
                pos += 32
            if has_ea:
                struct.pack_into('<II', raw, pos, 0xE0, 32)
                struct.pack_into('<IH', raw, pos + 16, 4, 24)
                pos += 32
            used = pos + 4
            struct.pack_into('<HHI', raw, 20, 56, flags, used)
            struct.pack_into('<I', raw, used - 4, 0xffffffff)
            return raw

        def make_table(total_records=320, size_at_270=42):
            # Two non-256-aligned MFT extents (100 + remaining records) to test extent boundary alignment.
            table = bytearray(total_records * 1024)
            header = base_record(1, 140)
            struct.pack_into('<IIB', header, 56, 0x80, 80, 1)
            struct.pack_into('<QQH', header, 72, 0, total_records * 2 - 1, 64)
            # Two runs: 200 clusters (100 records) at LCN 10, then remaining clusters at LCN 500
            c1 = 200
            c2 = total_records * 2 - c1
            # Encode runlist: header 0x22 (2-byte len, 2-byte delta): len=c1, delta=10; then len=c2, delta=490
            header[120:131] = struct.pack('<BHHBHHB', 0x22, c1, 10, 0x22, c2, 490, 0)
            table[:1024] = header
            table[5 * 1024:6 * 1024] = base_record(3, 60)
            # Record 16: directory 'docs'
            table[16 * 1024:17 * 1024] = make_entry('docs', flags=3)
            # Record 17: file with DOS alias & EA
            table[17 * 1024:18 * 1024] = make_entry('readme.txt', parent_idx=16, size=9, dos_alias='README~1.TXT', has_ea=True)
            # Record 18: split base in block 0, extension in record 260 (block 1) when table > 270
            table[18 * 1024:19 * 1024] = make_entry('split.bin', size=17, split=(total_records > 270))
            # Record 19: reparse tag
            table[19 * 1024:20 * 1024] = make_entry('reparse.lnk', size=0, reparse_tag=0xA000000C)
            # Record 20 & 21: name conflict 'dup.txt'
            table[20 * 1024:21 * 1024] = make_entry('dup.txt', size=5)
            table[21 * 1024:22 * 1024] = make_entry('dup.txt', size=6)
            if total_records > 270:
                table[260 * 1024:261 * 1024] = make_entry('split_alias.bin', flags=1, base_ref=(1 << 48) | 18)
                # Record 270 (in block 1): file whose size we can mutate later
                table[270 * 1024:271 * 1024] = make_entry('payload.dat', size=size_at_270)
            return table

        def make_reader(table, serial=111111):
            extent1 = 200 * 512
            def read_at(offset, size):
                if 10 * 512 <= offset < 10 * 512 + extent1:
                    rel = offset - 10 * 512
                    return bytes(table[rel:rel + size])
                if 500 * 512 <= offset:
                    rel = extent1 + (offset - 500 * 512)
                    return bytes(table[rel:rel + size])
                raise AssertionError(f'unexpected offset {offset}')
            return (read_at, 512, 512, 1024, len(table), 10, 2000, serial)

        def snapshot_index(index):
            root_entries = []
            conflicts = []
            for e in index.scandir('C:\\'):
                if isinstance(e, ntfs.ConflictedEntry):
                    conflicts.append(e.name)
                else:
                    root_entries.append((e.name, e.metadata.st_size, e.metadata.st_reparse_tag))
            docs_entries = [(e.name, e.metadata.st_size, e.metadata.st_file_attributes) for e in index.scandir('C:\\docs')]
            return sorted(root_entries), sorted(docs_entries), sorted(conflicts)

        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            # Seed obsolete v1 cache files to ensure v1 cleanup runs cleanly.
            (cache_dir / 'mft-C-v1.sqlite').write_bytes(b'old-v1')
            table = make_table(320, size_at_270=42)
            reader = make_reader(table, serial=111111)

            # Baseline without cache
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
                plain = ntfs.open_index('C:\\', threading.Event(), lambda *_: None)
            expected = snapshot_index(plain)

            # 1. First cached run (all misses)
            events = []
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
                idx1 = ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                       trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
            self.assertFalse((cache_dir / 'mft-C-v1.sqlite').exists())
            self.assertEqual(snapshot_index(idx1), expected)
            cache_ev1 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev1['hit_blocks'], cache_ev1['decoded_blocks']), (0, 2))

            # Verify exact tuple types stored/restored by MftCache
            c_check = mft_cache.MftCache(cache_dir, 'C', volume_serial=111111)
            recs = list(c_check.records(memoryview(table[:256 * 1024]), 512, 1024, 0,
                                        ntfs.decode_records, ntfs.Record))
            rec17 = next(r for r, _ in recs if (r.reference & ntfs.REF_MASK) == 17)
            self.assertIsInstance(rec17.times, tuple)
            self.assertIsInstance(rec17.names[0], tuple)
            c_check.finish(False)

            # 2. Second cached run (100% hit, zero parse_record calls, zero DB writes)
            events.clear()
            db_path = cache_dir / 'mft-C-v2.sqlite'
            with closing(sqlite3.connect(db_path)) as observer:
                dv_before = observer.execute('PRAGMA data_version').fetchone()[0]
                with (patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)),
                      patch.object(ntfs, 'parse_record', side_effect=AssertionError('should not decode on hit'))):
                    idx2 = ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                           trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
                self.assertEqual(observer.execute('PRAGMA data_version').fetchone()[0], dv_before)
            self.assertEqual(snapshot_index(idx2), expected)
            cache_ev2 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev2['hit_blocks'], cache_ev2['decoded_blocks']), (2, 0))

            # 3. Modify only block 1 (record 270): block 0 must hit, block 1 must miss
            table_mod = make_table(320, size_at_270=9)
            events.clear()
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_mod, serial=111111))):
                idx3 = ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                       trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
            cache_ev3 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev3['hit_blocks'], cache_ev3['decoded_blocks']), (1, 1))
            self.assertIn(('payload.dat', 9, 0), snapshot_index(idx3)[0])

            # 4. Cancelled scan must NOT persist partial changes
            table_cancel = make_table(320, size_at_270=1)
            cancel = threading.Event()
            def cancel_on_progress(done, est):
                if done >= 256:
                    cancel.set()
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_cancel, serial=111111))):
                self.assertIsNone(ntfs.open_index('C:\\', cancel, cancel_on_progress, cache_dir=cache_dir))
            # Original block 1 (size 9) must still hit
            events.clear()
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_mod, serial=111111))):
                ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
            cache_ev4 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev4['hit_blocks'], cache_ev4['decoded_blocks']), (2, 0))

            # 5. Corrupted payload in one row falls back cleanly and repairs that row
            with closing(sqlite3.connect(db_path)) as conn:
                conn.execute('UPDATE blocks SET records=? WHERE start=0', (b'corrupted',))
                conn.commit()
            events.clear()
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_mod, serial=111111))):
                idx5 = ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                       trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
            cache_ev5 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev5['hit_blocks'], cache_ev5['decoded_blocks']), (1, 1))
            self.assertIn(('payload.dat', 9, 0), snapshot_index(idx5)[0])

            # 6. Shrunk MFT (200 records = 1 block) prunes stale block 256
            table_shrunk = make_table(200)
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_shrunk, serial=111111))):
                ntfs.open_index('C:\\', threading.Event(), lambda *_: None, cache_dir=cache_dir)
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM blocks').fetchone()[0], 1)

            # 7. Volume serial change invalidates old blocks and replaces them
            events.clear()
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(make_reader(table_mod, serial=222222))):
                ntfs.open_index('C:\\', threading.Event(), lambda *_: None,
                                trace=lambda e, **f: events.append((e, f)), cache_dir=cache_dir)
            cache_ev7 = next(f for e, f in events if e == 'mft_cache')
            self.assertEqual((cache_ev7['hit_blocks'], cache_ev7['decoded_blocks']), (0, 2))
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("SELECT value FROM meta WHERE key='volume_serial'").fetchone()[0], '222222')

            # 8. Completely corrupted SQLite file gracefully disables cache without failing scan
            for suffix in ('', '-wal', '-shm'):
                (cache_dir / f'mft-C-v2.sqlite{suffix}').unlink(missing_ok=True)
            db_path.write_bytes(b'not a sqlite database at all')
            with patch.object(ntfs, 'volume_reader', return_value=nullcontext(reader)):
                idx8 = ntfs.open_index('C:\\', threading.Event(), lambda *_: None, cache_dir=cache_dir)
            self.assertEqual(snapshot_index(idx8), expected)
