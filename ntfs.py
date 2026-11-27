"""Read-only NTFS 3.1 MFT inventory. Windows is still responsible for file actions."""

import ctypes as ct
import os
import re
import stat
from collections import defaultdict
from contextlib import contextmanager
from ctypes import wintypes as wt
from dataclasses import dataclass
from struct import unpack_from

import cleaners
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

        yield read_at, sector, cluster, record, length, location, clusters
    finally:
        close(handle)


def fixed_record(raw, sector):
    require(raw[:4] == b'FILE', t('ntfs.err.bad_magic'))
    offset, count = unpack_from('<HH', raw, 4)
    require(count >= 2 and 8 <= offset and offset + 2 * count <= len(raw)
            and len(raw) % (count - 1) == 0, t('ntfs.err.bad_usa'))
    stride = len(raw) // (count - 1)
    require(stride in (512, sector), t('ntfs.err.bad_stride'))
    fixed = bytearray(raw)
    sequence = raw[offset:offset + 2]
    for index in range(1, count):
        end = index * stride
        require(raw[end - 2:end] == sequence, t('ntfs.err.inconsistent'))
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
    require(24 <= offset <= len(attribute) and size <= len(attribute) - offset, t('ntfs.err.bad_resident'))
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


def parse_record(raw, sector, number):
    if raw[:4] == b'\0\0\0\0' or (raw[:4] == b'FILE' and not (raw[22] & 1)):
        return None, 0
    fixed = fixed_record(raw, sector)
    sequence = unpack_from('<H', fixed, 16)[0]
    require(sequence != 0, t('ntfs.err.no_seq'))
    base = unpack_from('<Q', fixed, 32)[0]
    record = Record(number | (sequence << 48), bool(fixed[22] & 2), [], None, None, False, False)
    view = memoryview(fixed)
    offset, _, used = unpack_from('<HHI', fixed, 20)
    require(24 <= offset < used <= len(fixed), t('ntfs.err.bad_attr_bounds'))
    while offset + 4 <= used:
        kind = unpack_from('<I', fixed, offset)[0]
        if kind == 0xffffffff:
            return record, base
        require(offset + 16 <= used, t('ntfs.err.bad_attr_header'))
        length, form, named = unpack_from('<IBB', fixed, offset + 4)
        require(form <= 1 and length >= (64 if form else 24) and length % 8 == 0
                and offset + length <= used, t('ntfs.err.bad_attr_len'))
        attr = view[offset:offset + length]
        if kind == 0x10 and not form:
            value = resident(attr)
            require(len(value) >= 36, t('ntfs.err.bad_times'))
            creation, modified = unpack_from('<QQ', value)
            record.times = (filetime(creation), filetime(modified), unpack_from('<I', value, 32)[0])
        elif kind == 0x20:
            record.split = True
        elif kind == 0x30 and not form:
            value = resident(attr)
            require(len(value) >= 66 and 66 + value[64] * 2 <= len(value) and value[65] <= 3, t('ntfs.err.bad_name'))
            name = value[66:66 + value[64] * 2].tobytes().decode('utf-16-le', errors='surrogatepass')
            record.names.append((unpack_from('<Q', value)[0], value[65], name))
        elif kind == 0x80 and not named:
            if not form:
                record.size = len(resident(attr))
            elif unpack_from('<Q', attr, 16)[0] == 0:
                record.size = unpack_from('<q', attr, 48)[0]
                require(record.size >= 0, t('ntfs.err.bad_size'))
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


class Index:
    def __init__(self, root, reference, children):
        self.children = children
        self.directories = {root: reference}

    def scandir(self, path):
        # This generator has the same close/iteration interface as os.scandir.
        parent = self.directories.pop(path)
        for reference, name, meta in self.children.pop(parent, ()):
            child = os.path.join(path, name)
            if stat.S_ISDIR(meta.st_mode) and not cleaners.unsafe(meta):
                self.directories[child] = reference
            yield Entry(name, child, meta)


def build_index(root, reader, cancel, progress):
    read, sector, cluster, size, length, location, clusters = reader
    first = fixed_record(read(location * cluster, size), sector)
    runs = mft_runs(first, clusters, cluster, length)
    ordered = sorted(runs)
    require(runs[0][0] == location * cluster and all(a + count <= b for (a, count), (b, _) in zip(ordered, ordered[1:])),
            t('ntfs.err.overlap'))
    children = defaultdict(list)
    split = {}
    extensions = defaultdict(list)
    number = 0
    root_ref = None

    def add(record):
        # DOS aliases are alternate spellings of the long name, not additional hard links.
        names = [entry for entry in record.names if entry[1] != 2] or record.names
        if not names:
            return
        require(record.times is not None and (not record.directory or len({(p, n) for p, _, n in names}) == 1),
                t('ntfs.err.missing_times'))
        created, modified, attrs = record.times
        attrs |= REPARSE if record.reparse else 0
        # Files with no default data stream (for example, ADS-only files) have size zero.
        meta = EntryMeta(stat.S_IFDIR if record.directory else stat.S_IFREG, record.size or 0, modified, created, attrs,
                         record.tag)
        for parent, name in dict.fromkeys((parent, name) for parent, _, name in names):
            if parent & REF_MASK < 16 and parent & REF_MASK != ROOT_RECORD:
                continue
            require(bool(name) and not name.endswith(('.', ' ')) and not INVALID_NAME.search(name)
                    and name.split('.', 1)[0].rstrip().upper() not in _RESERVED_BASES, t('ntfs.err.unsafe_name'))
            children[parent].append((record.reference, name, meta))

    processed = 0
    tail = b''
    for offset, extent_size in runs:
        remaining = min(extent_size, length - processed)
        while remaining:
            if cancel.is_set():
                return None
            chunk = min(remaining, BLOCK)
            data = tail + read(offset, chunk)
            end = len(data) // size * size
            view = memoryview(data)
            for start in range(0, end, size):
                if number == ROOT_RECORD or number >= 16:
                    record, base = parse_record(view[start:start + size], sector, number)
                    if record is not None:
                        if number == ROOT_RECORD:
                            require(record.directory and not base, t('ntfs.err.no_root'))
                            root_ref = record.reference
                        elif base:
                            if base & REF_MASK >= 16:
                                extensions[base].append(record)
                        elif record.split:
                            split[record.reference] = record
                        else:
                            add(record)
                number += 1
            tail = data[end:]
            offset += chunk
            remaining -= chunk
            processed += chunk
            progress(number, length // size)
        if processed >= length:
            break
    require(root_ref is not None and processed == length and not tail, t('ntfs.err.incomplete'))
    for reference, record in split.items():
        if cancel.is_set():
            return None
        for extra in extensions.pop(reference, ()):
            record.names.extend(extra.names)
            if record.size is None:
                record.size = extra.size
            if record.times is None:
                record.times = extra.times
            record.reparse |= extra.reparse
            record.tag = record.tag or extra.tag
        add(record)
    # Stale extension records can be observed during volume changes; the directory walk is safer then.
    require(not extensions, t('ntfs.err.ext_mismatch'))
    for entries in children.values():
        require(len(entries) == len({name for _, name, _ in entries}), t('ntfs.err.dup_path'))
    return Index(root, root_ref, children)


def open_index(root, cancel, progress):
    with volume_reader(root) as reader:
        return build_index(root, reader, cancel, progress)
