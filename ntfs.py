"""Read-only NTFS 3.1 MFT inventory. Windows is still responsible for file actions."""

import ctypes as ct
import os
import re
import stat
import time
from collections import defaultdict
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from struct import unpack_from

import cleaners
from mft_cache import MftCache
from i18n import t


FSCTL_GET_NTFS_VOLUME_DATA = 0x00090064
GENERIC_READ = 0x80000000
SHARE_READ_WRITE_DELETE = 7
OPEN_EXISTING = 3
BAD_HANDLE = ct.c_void_p(-1).value
FILETIME_EPOCH = 116444736000000000
REPARSE = 0x400
UNAVAILABLE = REPARSE | 0x1000 | 0x40000 | 0x400000
REF_MASK = (1 << 48) - 1
ROOT_RECORD = 5
BLOCK = 4 * 1024 * 1024
MAX_RECORDS = 20_000_000
INVALID_NAME = re.compile(r'[\\/:*?"<>|\x00-\x1f\ud800-\udfff]')
RESERVED_NAME = re.compile(r'^(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³])$', re.I)
_RESERVED_BASES = frozenset({
    'CON', 'PRN', 'AUX', 'NUL', 'CONIN$', 'CONOUT$',
    *(f'COM{i}' for i in range(1, 10)),
    *(f'LPT{i}' for i in range(1, 10)),
    'COM¹', 'COM²', 'COM³', 'LPT¹', 'LPT²', 'LPT³',
})


class UnsupportedMft(ValueError):
    pass


def require(condition, reason):
    if not condition:
        raise UnsupportedMft(reason)


def api(kernel, name, result, *args):
    fn = getattr(kernel, name)
    fn.restype = result
    fn.argtypes = args
    return fn


@contextmanager
def volume_reader(root):
    kernel = ct.WinDLL('kernel32', use_last_error=True)
    get_type = api(kernel, 'GetDriveTypeW', wt.UINT, wt.LPCWSTR)
    require(get_type(root) in (2, 3), t('ntfs.err.local_only'))
    fs = ct.create_unicode_buffer(32)
    get_volume = api(kernel, 'GetVolumeInformationW', wt.BOOL, wt.LPCWSTR, wt.LPWSTR, wt.DWORD,
                     ct.c_void_p, ct.c_void_p, ct.c_void_p, wt.LPWSTR, wt.DWORD)
    if not get_volume(root, None, 0, None, None, None, fs, len(fs)):
        raise ct.WinError(ct.get_last_error())
    require(fs.value == 'NTFS', t('ntfs.err.non_ntfs', fs=fs.value))
    create = api(kernel, 'CreateFileW', wt.HANDLE, wt.LPCWSTR, wt.DWORD, wt.DWORD,
                 ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
    device = '\\\\.\\' + root[:2]
    handle = create(device, GENERIC_READ, SHARE_READ_WRITE_DELETE, None, OPEN_EXISTING, 0, None)
    if handle in (None, BAD_HANDLE):
        raise ct.WinError(ct.get_last_error())
    close = api(kernel, 'CloseHandle', wt.BOOL, wt.HANDLE)
    try:
        ioctl = api(kernel, 'DeviceIoControl', wt.BOOL, wt.HANDLE, wt.DWORD, ct.c_void_p, wt.DWORD,
                    ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p)
        counts = wt.DWORD()
        buffer = ct.create_string_buffer(256)
        if not ioctl(handle, FSCTL_GET_NTFS_VOLUME_DATA, None, 0, buffer, len(buffer), ct.byref(counts), None):
            raise ct.WinError(ct.get_last_error())
        require(counts.value >= 104 and unpack_from('<HH', buffer, 100) == (3, 1), t('ntfs.err.need_31'))
        serial = unpack_from('<Q', buffer, 0)[0]
        clusters = unpack_from('<q', buffer, 16)[0]
        sector, cluster, record = unpack_from('<III', buffer, 40)
        length, location = unpack_from('<qq', buffer, 56)
        require(sector in (512, 1024, 2048, 4096) and cluster >= sector and cluster % sector == 0
                and 512 <= record <= 65536 and record & (record - 1) == 0
                and clusters > location > 0 and length % record == 0 and 16 <= length // record <= MAX_RECORDS,
                t('ntfs.err.out_of_range'))
        seek = api(kernel, 'SetFilePointerEx', wt.BOOL, wt.HANDLE, ct.c_longlong, ct.c_void_p, wt.DWORD)
        read = api(kernel, 'ReadFile', wt.BOOL, wt.HANDLE, ct.c_void_p, wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p)
        alignment = max(4096, sector)
        aligned = ct.create_string_buffer(BLOCK + alignment)
        address = (ct.addressof(aligned) + alignment - 1) & ~(alignment - 1)

        def read_at(offset, size):
            padded = (size + sector - 1) // sector * sector
            require(0 <= offset and offset % sector == 0 and 0 < padded <= BLOCK
                    and offset + padded <= clusters * cluster, t('ntfs.err.bad_range'))
            if not seek(handle, offset, None, 0) or not read(handle, address, padded, ct.byref(counts), None):
                raise ct.WinError(ct.get_last_error())
            require(counts.value == padded, t('ntfs.err.short_read'))
            return ct.string_at(address, size)

        yield read_at, sector, cluster, record, length, location, clusters, serial
    finally:
        close(handle)


def fixed_record(raw, sector):
    if raw[:4] != b'FILE':
        raise UnsupportedMft(t('ntfs.err.bad_magic'))
    offset, count = unpack_from('<HH', raw, 4)
    if not (count >= 2 and 8 <= offset and offset + 2 * count <= len(raw) and len(raw) % (count - 1) == 0):
        raise UnsupportedMft(t('ntfs.err.bad_usa'))
    stride = len(raw) // (count - 1)
    if stride not in (512, sector):
        raise UnsupportedMft(t('ntfs.err.bad_stride'))
    fixed = bytearray(raw)
    sequence = raw[offset:offset + 2]
    for index in range(1, count):
        end = index * stride
        if raw[end - 2:end] != sequence:
            raise UnsupportedMft(t('ntfs.err.inconsistent'))
        start = offset + 2 * index
        fixed[end - 2:end] = raw[start:start + 2]
    return fixed


def attributes(record):
    offset, _, used = unpack_from('<HHI', record, 20)
    require(24 <= offset < used <= len(record), t('ntfs.err.bad_attr_bounds'))
    view = memoryview(record)
    while offset + 4 <= used:
        kind = unpack_from('<I', record, offset)[0]
        if kind == 0xffffffff:
            return
        require(offset + 16 <= used, t('ntfs.err.bad_attr_header'))
        length, form, name_len = unpack_from('<IBB', record, offset + 4)
        require(form <= 1 and length >= (64 if form else 24) and length % 8 == 0
                and offset + length <= used, t('ntfs.err.bad_attr_len'))
        yield kind, form, name_len, view[offset:offset + length]
        offset += length
    raise UnsupportedMft(t('ntfs.err.no_attr_end'))


def resident(attribute):
    size, offset = unpack_from('<IH', attribute, 16)
    if not (24 <= offset <= len(attribute) and size <= len(attribute) - offset):
        raise UnsupportedMft(t('ntfs.err.bad_resident'))
    return attribute[offset:offset + size]


def mft_runs(record, clusters, cluster_size, valid_length):
    for kind, form, named, attr in attributes(record):
        if kind != 0x80 or named:
            continue
        require(form == 1 and unpack_from('<H', attr, 12)[0] == 0, t('ntfs.err.bad_data_form'))
        first, last, cursor = unpack_from('<QQH', attr, 16)
        require(first == 0 and 64 <= cursor < len(attr), t('ntfs.err.bad_data_start'))
        lcn = covered = 0
        extents = []
        while cursor < len(attr) and attr[cursor]:
            header = attr[cursor]
            cursor += 1
            width, delta = header & 15, header >> 4
            require(0 < width <= 8 and 0 < delta <= 8 and cursor + width + delta <= len(attr), t('ntfs.err.bad_data_layout'))
            count = int.from_bytes(attr[cursor:cursor + width], 'little')
            cursor += width
            lcn += int.from_bytes(attr[cursor:cursor + delta], 'little', signed=True)
            cursor += delta
            require(count > 0 and 0 < lcn and lcn + count <= clusters and covered + count <= last + 1,
                    t('ntfs.err.data_oob'))
            extents.append((lcn * cluster_size, count * cluster_size))
            covered += count
        require(cursor < len(attr) and covered == last + 1 and covered * cluster_size >= valid_length,
                t('ntfs.err.need_extents'))
        return extents
    raise UnsupportedMft(t('ntfs.err.no_data'))


def filetime(value):
    value = (value - FILETIME_EPOCH) * 100 if value else 0
    return value if -(1 << 63) <= value < (1 << 63) else 0


@dataclass(slots=True)
class Record:
    reference: int
    directory: bool
    names: list
    size: int | None
    times: tuple | None
    reparse: bool
    split: bool
    tag: int = 0
    has_ea: bool = False


def parse_record(raw, sector, number):
    if raw[:4] == b'\0\0\0\0' or (raw[:4] == b'FILE' and not (raw[22] & 1)):
        return None, 0
    fixed = fixed_record(raw, sector)
    sequence = unpack_from('<H', fixed, 16)[0]
    if sequence == 0:
        raise UnsupportedMft(t('ntfs.err.no_seq'))
    base = unpack_from('<Q', fixed, 32)[0]
    record = Record(number | (sequence << 48), bool(fixed[22] & 2), [], None, None, False, False)
    view = memoryview(fixed)
    offset, _, used = unpack_from('<HHI', fixed, 20)
    if not 24 <= offset < used <= len(fixed):
        raise UnsupportedMft(t('ntfs.err.bad_attr_bounds'))
    while offset + 4 <= used:
        kind = unpack_from('<I', fixed, offset)[0]
        if kind == 0xffffffff:
            return record, base
        if offset + 16 > used:
            raise UnsupportedMft(t('ntfs.err.bad_attr_header'))
        length, form, named = unpack_from('<IBB', fixed, offset + 4)
        if not (form <= 1 and length >= (64 if form else 24) and length % 8 == 0 and offset + length <= used):
            raise UnsupportedMft(t('ntfs.err.bad_attr_len'))
        attr = view[offset:offset + length]
        if kind == 0x10 and not form:
            value = resident(attr)
            if len(value) < 36:
                raise UnsupportedMft(t('ntfs.err.bad_times'))
            creation, modified = unpack_from('<QQ', value)
            record.times = (filetime(creation), filetime(modified), unpack_from('<I', value, 32)[0])
        elif kind == 0x20:
            record.split = True
        elif kind == 0x30 and not form:
            value = resident(attr)
            if not (len(value) >= 66 and 66 + value[64] * 2 <= len(value) and value[65] <= 3):
                raise UnsupportedMft(t('ntfs.err.bad_name'))
            name = value[66:66 + value[64] * 2].tobytes().decode('utf-16-le', errors='surrogatepass')
            record.names.append((unpack_from('<Q', value)[0], value[65], name))
        elif kind == 0x80 and not named:
            if not form:
                record.size = len(resident(attr))
            elif unpack_from('<Q', attr, 16)[0] == 0:
                record.size = unpack_from('<q', attr, 48)[0]
                if record.size < 0:
                    raise UnsupportedMft(t('ntfs.err.bad_size'))
        elif kind in (0xD0, 0xE0):
            record.has_ea = True
        elif kind == 0xC0:
            record.reparse = True
            if not form:
                value = resident(attr)
                record.tag = unpack_from('<I', value)[0] if len(value) >= 4 else 0
        offset += length
    raise UnsupportedMft(t('ntfs.err.no_attr_end'))


@dataclass(slots=True)
class EntryMeta:
    st_mode: int
    st_size: int
    st_mtime_ns: int
    st_ctime_ns: int
    st_file_attributes: int
    st_reparse_tag: int = 0

    @property
    def st_mtime(self):
        return self.st_mtime_ns / 1_000_000_000


@dataclass(slots=True)
class Entry:
    name: str
    path: str
    metadata: EntryMeta

    def stat(self, *, follow_symlinks=False):
        return self.metadata

    def is_symlink(self):
        return False


@dataclass(slots=True)
class ConflictedEntry:
    name: str
    path: str
    parent_reference: int
    references: set[int]
    trace: object

    def stat(self, *, follow_symlinks=False):
        # Never insert either candidate into the scan's actionable inventory.
        if self.trace:
            live_reference = None
            try:
                parent = os.lstat(os.path.dirname(self.path))
                if parent.st_ino != self.parent_reference or cleaners.unsafe(parent):
                    outcome = 'parent_changed'
                else:
                    live_reference = os.lstat(self.path).st_ino
                    outcome = 'matched' if live_reference in self.references else 'replaced'
            except FileNotFoundError:
                outcome = 'missing'
            except OSError:
                outcome = 'unavailable'
            self.trace('mft_name_resolution', path=self.path, parent=self.parent_reference,
                       candidates=sorted(self.references), live_reference=live_reference,
                       outcome=outcome, action='skip')
        raise OSError(t('ntfs.err.conflict_skipped'))


@dataclass(slots=True)
class AttributeCheckEntry:
    name: str
    path: str
    reference: int
    directories: dict

    def stat(self, *, follow_symlinks=False):
        # 0x40000 on disk can denote extended attributes. Ask Windows for the
        # live flags before applying the recall/offline policy to this entry.
        meta = os.lstat(self.path)
        if meta.st_ino != self.reference:
            raise OSError(t('engine.err.changed_since_scan'))
        if stat.S_ISDIR(meta.st_mode) and not cleaners.unsafe(meta):
            self.directories[self.path] = self.reference
        return meta

    def is_symlink(self):
        return False


class Index:
    def __init__(self, root, reference, children, conflicts, trace):
        self.children = children
        self.directories = {root: reference}
        self.conflicts = conflicts
        self.trace = trace

    def scandir(self, path):
        # This generator has the same close/iteration interface as os.scandir.
        parent = self.directories.pop(path)
        siblings = self.children.pop(parent, None)
        if siblings is None:
            return
        conflicts = self.conflicts.pop(parent, None)
        for name, (reference, meta) in siblings.items():
            child = os.path.join(path, name)
            if conflicts and name in conflicts:
                yield ConflictedEntry(name, child, parent, conflicts[name], self.trace)
                continue
            if meta.st_file_attributes & 0x40000 and not meta.st_file_attributes & (0x1000 | 0x400000):
                yield AttributeCheckEntry(name, child, reference, self.directories)
                continue
            if stat.S_ISDIR(meta.st_mode) and not cleaners.unsafe(meta):
                self.directories[child] = reference
            yield Entry(name, child, meta)


def decode_records(block, sector, size, start):
    for offset in range(0, len(block), size):
        number = start + offset // size
        if number == ROOT_RECORD or number >= 16:
            record, base = parse_record(block[offset:offset + size], sector, number)
            if record is not None:
                yield record, base


def build_index(root, reader, cancel, progress, trace=None, cache=None):
    read, sector, cluster, size, length, location, clusters, *_ = reader
    first = fixed_record(read(location * cluster, size), sector)
    runs = mft_runs(first, clusters, cluster, length)
    ordered = sorted(runs)
    require(runs[0][0] == location * cluster and all(a + count <= b for (a, count), (b, _) in zip(ordered, ordered[1:])),
            t('ntfs.err.overlap'))
    children = defaultdict(dict)
    conflicts = defaultdict(dict)
    split = {}
    extensions = defaultdict(list)
    number = 0
    root_ref = None

    def add(record):
        # DOS aliases are alternate spellings of the long name, not additional hard links.
        if not record.names:
            return
        if len(record.names) == 1:
            parent, _, name = record.names[0]
            links = ((parent, name),)
        else:
            names = [entry for entry in record.names if entry[1] != 2] or record.names
            links = dict.fromkeys((parent, name) for parent, _, name in names)
        if record.times is None or (record.directory and len(links) != 1):
            raise UnsupportedMft(t('ntfs.err.missing_times'))
        created, modified, attrs = record.times
        attrs |= REPARSE if record.reparse else 0
        if record.has_ea and not attrs & REPARSE:
            # FILE_ATTRIBUTE_EA on disk shares a bit with RECALL_ON_OPEN in
            # enumeration results. The EA attribute confirms the on-disk meaning.
            attrs &= ~0x40000
        # Files with no default data stream (for example, ADS-only files) have size zero.
        meta = EntryMeta(stat.S_IFDIR if record.directory else stat.S_IFREG, record.size or 0, modified, created, attrs,
                         record.tag)
        for parent, name in links:
            if parent & REF_MASK < 16 and parent & REF_MASK != ROOT_RECORD:
                continue
            if (not name or name.endswith(('.', ' ')) or INVALID_NAME.search(name)
                    or name.split('.', 1)[0].rstrip().upper() in _RESERVED_BASES):
                raise UnsupportedMft(t('ntfs.err.unsafe_name'))
            siblings = children[parent]
            if name in siblings:
                if trace:
                    trace('mft_name_conflict', root=root, parent=parent, name=name,
                          first_reference=siblings[name][0], second_reference=record.reference)
                references = conflicts[parent].setdefault(name, {siblings[name][0]})
                references.add(record.reference)
                continue
            siblings[name] = (record.reference, meta)

    block_bytes = size * 256
    processed = 0
    tail = b''

    def consume(block):
        nonlocal number, root_ref
        records = (decode_records(block, sector, size, number) if cache is None else
                   cache.records(block, sector, size, number, decode_records, Record))
        for record, base in records:
            if record.reference & REF_MASK == ROOT_RECORD:
                if not record.directory or base:
                    raise UnsupportedMft(t('ntfs.err.no_root'))
                root_ref = record.reference
            elif base:
                if base & REF_MASK >= 16:
                    extensions[base].append(record)
            elif record.split:
                split[record.reference] = record
            else:
                add(record)
        number += len(block) // size

    for offset, extent_size in runs:
        remaining = min(extent_size, length - processed)
        while remaining:
            if cancel.is_set():
                return None
            chunk = min(remaining, BLOCK)
            data = tail + read(offset, chunk)
            full = len(data) // block_bytes * block_bytes
            view = memoryview(data)
            for offset_in_chunk in range(0, full, block_bytes):
                consume(view[offset_in_chunk:offset_in_chunk + block_bytes])
            tail = data[full:]
            offset += chunk
            remaining -= chunk
            processed += chunk
            progress(number, length // size)
        if processed >= length:
            break
    if cancel.is_set():
        return None
    if tail and len(tail) % size == 0:
        consume(memoryview(tail))
        tail = b''
        progress(number, length // size)
    if root_ref is None or processed != length or tail:
        raise UnsupportedMft(t('ntfs.err.incomplete'))
    for reference, record in split.items():
        if cancel.is_set():
            return None
        for extra in extensions.pop(reference, ()):
            record.names.extend(extra.names)
            if record.size is None:
                record.size = extra.size
            if record.times is None:
                record.times = extra.times
            record.has_ea |= extra.has_ea
            record.reparse |= extra.reparse
            record.tag = record.tag or extra.tag
        add(record)
    # Stale extension records can be observed during volume changes; the directory walk is safer then.
    if extensions:
        raise UnsupportedMft(t('ntfs.err.ext_mismatch'))
    return Index(root, root_ref, children, conflicts, trace)


def open_index(root, cancel, progress, *, trace=None, conflict_trace=None, cache_dir=None):

    started = time.perf_counter()
    read_seconds = 0.0
    read_bytes = 0
    cache = None
    index = None
    try:
        with volume_reader(root) as reader:
            if cache_dir is not None:
                volume_serial = reader[7] if len(reader) > 7 else None
                cache = MftCache(cache_dir, root[0].upper(), volume_serial=volume_serial)
            if trace is None:
                index = build_index(root, reader, cancel, progress, conflict_trace, cache)
                return index
            read, *geometry = reader

            def timed_read(offset, size):
                nonlocal read_seconds, read_bytes
                before = time.perf_counter()
                try:
                    data = read(offset, size)
                    read_bytes += len(data)
                    return data
                finally:
                    read_seconds += time.perf_counter() - before

            index = build_index(root, (timed_read, *geometry), cancel, progress, trace, cache)
            return index
    finally:
        if cache is not None:
            cache.finish(index is not None)
            if trace:
                trace('mft_cache', root=root, hit_blocks=cache.hits, decoded_blocks=cache.misses)
        if trace:
            elapsed = time.perf_counter() - started
            trace('mft_attempt', root=root, seconds=elapsed, read_seconds=read_seconds,
                  read_bytes=read_bytes, setup_parse_build_seconds=elapsed - read_seconds)
