"""Verified block cache for the read-only MFT decoder."""
from contextlib import closing
import hashlib
import sqlite3
from struct import Struct, pack, unpack_from
import zlib

try:
    from blake3 import blake3 as _blake3
except ImportError:
    _blake3 = None

_ALGO = b'b3' if _blake3 is not None else b's2'
_MAGIC = b'TDMC2\x00'
_REC_PACK = Struct('<QQqBHIqqI')
_NAME_PACK = Struct('<QBH')


def _hash(data):
    return _blake3(data).digest() if _blake3 is not None else hashlib.sha256(data).digest()


def _block_digest(block, sector, size, start):
    header = pack('<2sIIII', _ALGO, start, len(block), sector, size)
    hasher = _blake3(header) if _blake3 is not None else hashlib.sha256(header)
    hasher.update(block)
    return hasher.digest()


def _pack_records(records):
    out = bytearray(_MAGIC)
    out.extend(pack('<I', len(records)))
    for record, base in records:
        flags = (
            (1 if record.directory else 0)
            | (2 if record.reparse else 0)
            | (4 if record.split else 0)
            | (8 if record.has_ea else 0)
            | (16 if record.times is not None else 0)
        )
        size = -1 if record.size is None else record.size
        ctime, mtime, attrs = record.times if record.times is not None else (0, 0, 0)
        out.extend(_REC_PACK.pack(
            record.reference, base, size, flags, len(record.names), record.tag, ctime, mtime, attrs,
        ))
        for parent, namespace, name in record.names:
            encoded = name.encode('utf-8', 'surrogatepass')
            out.extend(_NAME_PACK.pack(parent, namespace, len(encoded)))
            out.extend(encoded)
    return zlib.compress(out, 1)


def _unpack_records(blob, record_type):
    raw = zlib.decompress(blob)
    view = memoryview(raw)
    if len(view) < 10 or bytes(view[:6]) != _MAGIC:
        raise ValueError('bad cache header')
    count = unpack_from('<I', view, 6)[0]
    pos = 10
    limit = len(view)
    rec_size = _REC_PACK.size
    name_size = _NAME_PACK.size
    if count > (limit - pos) // rec_size:
        raise ValueError('truncated cache records')
    unpack_rec = _REC_PACK.unpack_from
    unpack_name = _NAME_PACK.unpack_from
    records = []
    append = records.append
    for _ in range(count):
        if pos + rec_size > limit:
            raise ValueError('truncated cache record')
        reference, base, size, flags, ncount, tag, ctime, mtime, attrs = unpack_rec(view, pos)
        pos += rec_size
        if pos + ncount * name_size > limit:
            raise ValueError('truncated cache names')
        names = []
        for _ in range(ncount):
            parent, namespace, nlen = unpack_name(view, pos)
            pos += name_size
            if pos + nlen > limit:
                raise ValueError('truncated cache name')
            name = bytes(view[pos:pos + nlen]).decode('utf-8', 'surrogatepass')
            pos += nlen
            names.append((parent, namespace, name))
        times = (ctime, mtime, attrs) if (flags & 16) else None
        append((record_type(
            reference, bool(flags & 1), names, None if size < 0 else size, times,
            bool(flags & 2), bool(flags & 4), tag, bool(flags & 8),
        ), base))
    if pos != limit:
        raise ValueError('trailing cache bytes')
    return records


class MftCache:
    def __init__(self, directory, drive, volume_serial=None):
        self.db = None
        self.hits = self.misses = 0
        self._existing = set()
        self._seen = set()
        self._dirty = False
        try:
            directory.mkdir(parents=True, exist_ok=True)
            for suffix in ('', '-wal', '-shm'):
                try:
                    (directory / f'mft-{drive}-v1.sqlite{suffix}').unlink(missing_ok=True)
                except OSError:
                    pass
            self.db = sqlite3.connect(directory / f'mft-{drive}-v2.sqlite', timeout=0)
            self.db.execute('PRAGMA trusted_schema=OFF')
            self.db.execute('PRAGMA journal_mode=WAL')
            self.db.execute('PRAGMA synchronous=NORMAL')
            self.db.execute('PRAGMA temp_store=MEMORY')
            self.db.execute('CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)')
            self.db.execute('CREATE TABLE IF NOT EXISTS blocks (start INTEGER PRIMARY KEY, '
                            'digest BLOB, checksum BLOB, records BLOB)')
            if volume_serial is not None:
                serial_text = str(int(volume_serial))
                row = self.db.execute("SELECT value FROM meta WHERE key='volume_serial'").fetchone()
                if not row or row[0] != serial_text:
                    self.db.execute('DELETE FROM blocks')
                    self.db.execute("INSERT OR REPLACE INTO meta VALUES ('volume_serial', ?)", (serial_text,))
                    self._dirty = True
            self._existing = {row[0] for row in self.db.execute('SELECT start FROM blocks')}
        except (OSError, sqlite3.Error):
            self.disable()

    def disable(self):
        if self.db is not None:
            try:
                self.db.close()
            except sqlite3.Error:
                pass
            self.db = None

    def records(self, block, sector, size, start, decode, record_type):
        if self.db is None:
            yield from decode(block, sector, size, start)
            return
        self._seen.add(start)
        digest = _block_digest(block, sector, size, start)
        try:
            row = self.db.execute('SELECT checksum, records FROM blocks WHERE start=? AND digest=?',
                                  (start, digest)).fetchone()
            if row and _hash(row[1]) == row[0]:
                try:
                    decoded = _unpack_records(row[1], record_type)
                    self.hits += 1
                    yield from decoded
                    return
                except (ValueError, UnicodeError, zlib.error):
                    pass
        except sqlite3.Error:
            self.disable()

        self.misses += 1
        decoded = list(decode(block, sector, size, start))
        if self.db is not None:
            payload = _pack_records(decoded)
            try:
                self.db.execute('INSERT OR REPLACE INTO blocks VALUES (?,?,?,?)',
                                (start, digest, _hash(payload), payload))
                self._dirty = True
            except sqlite3.Error:
                self.disable()
        yield from decoded

    def finish(self, complete):
        if self.db is not None:
            with closing(self.db):
                if complete:
                    try:
                        stale = list(self._existing - self._seen)
                        if stale:
                            for offset in range(0, len(stale), 900):
                                chunk = stale[offset:offset + 900]
                                placeholders = ','.join('?' * len(chunk))
                                self.db.execute(f'DELETE FROM blocks WHERE start IN ({placeholders})', chunk)
                            self._dirty = True
                        if self._dirty:
                            self.db.commit()
                    except sqlite3.Error:
                        pass
            self.db = None
