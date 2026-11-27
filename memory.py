"""RAM, commit and page file facts, plus a page file size suggestion.

Everything here is read-only and needs no administrator rights:
GetPerformanceInfo for RAM and commit, NtQuerySystemInformation for per-file page
file use and peak, and the registry for the configured size and crash dump type.
"""

import ctypes as ct
import winreg
from ctypes import wintypes as wt
from dataclasses import dataclass, field

from i18n import t

GIB = 1024 ** 3
MEMORY_KEY = r'SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management'
CRASH_KEY = r'SYSTEM\CurrentControlSet\Control\CrashControl'
DUMP_KEYS = {0: 'memory.dump.0', 1: 'memory.dump.1', 2: 'memory.dump.2', 3: 'memory.dump.3', 7: 'memory.dump.7'}


def dump_label(code):
    key = DUMP_KEYS.get(code)
    return t(key) if key else str(code)


@dataclass
class PageFile:
    path: str
    size: int
    in_use: int
    peak: int


@dataclass
class MemoryReport:
    ram: int
    commit_total: int
    commit_limit: int
    commit_peak: int
    uptime_hours: float
    files: list = field(default_factory=list)
    configured: list = field(default_factory=list)
    automatic: bool = False
    dump: int = 7
    suggest_min: int = 0
    suggest_max: int = 0
    reasons: list = field(default_factory=list)


class PerformanceInfo(ct.Structure):
    _fields_ = [('cb', wt.DWORD), ('CommitTotal', ct.c_size_t), ('CommitLimit', ct.c_size_t),
                ('CommitPeak', ct.c_size_t), ('PhysicalTotal', ct.c_size_t), ('PhysicalAvailable', ct.c_size_t),
                ('SystemCache', ct.c_size_t), ('KernelTotal', ct.c_size_t), ('KernelPaged', ct.c_size_t),
                ('KernelNonpaged', ct.c_size_t), ('PageSize', ct.c_size_t), ('HandleCount', wt.DWORD),
                ('ProcessCount', wt.DWORD), ('ThreadCount', wt.DWORD)]


def page_files(page_size):
    """Per-file size, current use and peak since boot (SystemPageFileInformation)."""
    buffer = ct.create_string_buffer(64 * 1024)
    length = wt.ULONG()
    status = ct.windll.ntdll.NtQuerySystemInformation(18, buffer, len(buffer), ct.byref(length))
    if status != 0:
        return []
    result, offset = [], 0
    pointer_size = ct.sizeof(ct.c_void_p)
    name_offset = 16  # NextEntryOffset, TotalSize, TotalInUse, PeakUsage (4 ULONGs)
    while True:
        next_entry, total, in_use, peak = (ct.c_ulong.from_buffer(buffer, offset + i * 4).value for i in range(4))
        name_length = ct.c_ushort.from_buffer(buffer, offset + name_offset).value
        address = ct.c_void_p.from_buffer(buffer, offset + name_offset + pointer_size).value
        name = ct.wstring_at(address, name_length // 2) if address and name_length else ''
        result.append(PageFile(name.removeprefix('\\??\\'), total * page_size, in_use * page_size, peak * page_size))
        if not next_entry:
            return result
        offset += next_entry


class ProcessCounters(ct.Structure):
    _fields_ = [('cb', wt.DWORD), ('PageFaultCount', wt.DWORD), ('PeakWorkingSetSize', ct.c_size_t),
                ('WorkingSetSize', ct.c_size_t), ('QuotaPeakPagedPoolUsage', ct.c_size_t),
                ('QuotaPagedPoolUsage', ct.c_size_t), ('QuotaPeakNonPagedPoolUsage', ct.c_size_t),
                ('QuotaNonPagedPoolUsage', ct.c_size_t), ('PagefileUsage', ct.c_size_t),
                ('PeakPagefileUsage', ct.c_size_t), ('PrivateUsage', ct.c_size_t)]


def top_processes(count=5):
    """Programs holding the most committed (private) memory, merged by name."""
    kernel, psapi = ct.windll.kernel32, ct.windll.psapi
    kernel.OpenProcess.restype = wt.HANDLE
    ids = (wt.DWORD * 4096)()
    needed = wt.DWORD()
    if not psapi.EnumProcesses(ids, ct.sizeof(ids), ct.byref(needed)):
        return []
    totals = {}
    name = ct.create_unicode_buffer(260)
    for pid in ids[:needed.value // ct.sizeof(wt.DWORD)]:
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            continue
        try:
            counters = ProcessCounters()
            counters.cb = ct.sizeof(counters)
            size = wt.DWORD(len(name))
            if (psapi.GetProcessMemoryInfo(handle, ct.byref(counters), counters.cb)
                    and kernel.QueryFullProcessImageNameW(handle, 0, name, ct.byref(size))):
                label = name.value.rsplit('\\', 1)[-1]
                totals[label] = totals.get(label, 0) + counters.PrivateUsage
        finally:
            kernel.CloseHandle(handle)
    return sorted(totals.items(), key=lambda pair: -pair[1])[:count]


def registry(key, name, default=None):
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return default


def read():
    info = PerformanceInfo()
    info.cb = ct.sizeof(info)
    if not ct.windll.psapi.GetPerformanceInfo(ct.byref(info), info.cb):
        raise ct.WinError()
    page = info.PageSize
    ct.windll.kernel32.GetTickCount64.restype = ct.c_ulonglong
    report = MemoryReport(info.PhysicalTotal * page, info.CommitTotal * page, info.CommitLimit * page,
                          info.CommitPeak * page, ct.windll.kernel32.GetTickCount64() / 3_600_000)
    report.files = page_files(page)
    configured = registry(MEMORY_KEY, 'PagingFiles', []) or []
    report.configured = [line for line in configured if line.strip()]
    # '?:\pagefile.sys' or '<path> 0 0' means Windows manages the size.
    report.automatic = any(line.startswith('?:') or line.split()[1:] == ['0', '0'] for line in report.configured)
    report.dump = registry(CRASH_KEY, 'CrashDumpEnabled', 7)
    suggest(report)
    return report


def suggest(report):
    """Page file range that keeps the busiest moment since boot covered, with 20% headroom."""
    ram = report.ram
    peak_extra = max(0, report.commit_peak - ram)  # what the page file had to back at the busiest moment
    used_peak = sum(item.peak for item in report.files)
    reasons = [t('memory.suggest.commit', hours=report.uptime_hours, peak=report.commit_peak / GIB,
                 ram=ram / GIB, extra=peak_extra / GIB, used=used_peak / GIB)]
    if report.dump == 1:
        dump_need = ram + 257 * 1024 ** 2
        reasons.append(t('memory.suggest.full_dump'))
    elif report.dump in (2, 7):
        dump_need = 4 * GIB if ram <= 64 * GIB else 8 * GIB
        dump_name = dump_label(report.dump) if report.dump in DUMP_KEYS else t('memory.dump.auto_short')
        reasons.append(t('memory.suggest.auto_dump', dump=dump_name, need=dump_need / GIB))
    else:
        dump_need = 1 * GIB
    floor = 8 * GIB if ram < 64 * GIB else 4 * GIB
    low = max(peak_extra * 1.2, used_peak * 1.5, dump_need, floor)
    report.suggest_min = round_gib(low)
    report.suggest_max = round_gib(max(low * 1.5, low + 8 * GIB))
    usage = report.commit_total / report.commit_limit if report.commit_limit else 0
    if usage >= 0.8:
        reasons.append(t('memory.suggest.tight', total=report.commit_total / GIB, limit=report.commit_limit / GIB, usage=usage))
    if report.uptime_hours < 24:
        reasons.append(t('memory.suggest.short_uptime'))
    report.reasons = reasons
    return report


def round_gib(value):
    return int(-(-value // (4 * GIB)) * 4 * GIB)  # round up to 4 GB steps


def describe(report, current_size):
    """Text shown when pagefile.sys is selected."""
    lines = []
    files = ' · '.join(t('memory.file_item', path=item.path, size=item.size / GIB,
                         in_use=item.in_use / GIB, peak=item.peak / GIB)
                       for item in report.files) or t('memory.no_pagefile')
    lines.append(t('memory.summary', ram=report.ram / GIB, total=report.commit_total / GIB,
                   limit=report.commit_limit / GIB, files=files))
    mode = t('memory.mode_auto') if report.automatic else t('memory.mode_custom')
    lines.append(t('memory.config', mode=mode, dump=dump_label(report.dump)))
    lines += report.reasons
    try:
        heavy = top_processes()
    except OSError:
        heavy = []
    if heavy:
        lines.append(t('memory.top_procs', procs=', '.join(f'{name} {size / GIB:.1f} GB' for name, size in heavy)))
    gap = current_size - report.suggest_max
    if current_size < report.suggest_min or report.commit_peak > report.ram * 1.5:
        verdict = t('memory.verdict_keep', min=report.suggest_min / GIB, max=report.suggest_max / GIB,
                    peak=report.commit_peak / GIB, ram=report.ram / GIB)
    elif gap >= 4 * GIB:
        verdict = t('memory.verdict_shrink', min=report.suggest_min / GIB, max=report.suggest_max / GIB, gap=gap / GIB)
    else:
        verdict = t('memory.verdict_ok', min=report.suggest_min / GIB, max=report.suggest_max / GIB)
    lines.append(verdict)
    lines.append(t('memory.howto'))
    return '\n'.join(lines)


def describe_hibernate(report, current_size):
    return '\n'.join((
        t('memory.hiber_1', size=current_size / GIB, ram=report.ram / GIB),
        t('memory.hiber_2'),
        t('memory.hiber_3'),
    ))
