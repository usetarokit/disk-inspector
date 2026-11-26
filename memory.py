"""RAM, commit and page file facts, plus a page file size suggestion.

Everything here is read-only and needs no administrator rights:
GetPerformanceInfo for RAM and commit, NtQuerySystemInformation for per-file page
file use and peak, and the registry for the configured size and crash dump type.
"""

import ctypes as ct
import winreg
from ctypes import wintypes as wt
from dataclasses import dataclass, field

GIB = 1024 ** 3
MEMORY_KEY = r'SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management'
CRASH_KEY = r'SYSTEM\CurrentControlSet\Control\CrashControl'
DUMPS = {0: '不寫入傾印', 1: '完整記憶體傾印', 2: '核心記憶體傾印', 3: '小型記憶體傾印', 7: '自動記憶體傾印'}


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
    reasons = [f'開機 {report.uptime_hours:.0f} 小時內，程式向系統要的記憶體（承諾量）最高到 {report.commit_peak / GIB:.1f} GB，'
               f'但實體記憶體只有 {ram / GIB:.0f} GB；超出的 {peak_extra / GIB:.1f} GB 要靠分頁檔撐住。'
               f'實際寫進分頁檔的最多 {used_peak / GIB:.1f} GB。']
    if report.dump == 1:
        dump_need = ram + 257 * 1024 ** 2
        reasons.append('當機傾印設為「完整記憶體傾印」，分頁檔至少要等於記憶體大小加 257 MB。')
    elif report.dump in (2, 7):
        dump_need = 4 * GIB if ram <= 64 * GIB else 8 * GIB
        reasons.append(f'當機傾印為「{DUMPS.get(report.dump, "自動")}」，需保留約 {dump_need / GIB:.0f} GB 寫入傾印。')
    else:
        dump_need = 1 * GIB
    floor = 8 * GIB if ram < 64 * GIB else 4 * GIB
    low = max(peak_extra * 1.2, used_peak * 1.5, dump_need, floor)
    report.suggest_min = round_gib(low)
    report.suggest_max = round_gib(max(low * 1.5, low + 8 * GIB))
    usage = report.commit_total / report.commit_limit if report.commit_limit else 0
    if usage >= 0.8:
        reasons.append(f'現在承諾量 {report.commit_total / GIB:.1f} GB，已用掉上限 {report.commit_limit / GIB:.1f} GB 的 {usage:.0%}，記憶體很吃緊。')
    if report.uptime_hours < 24:
        reasons.append('開機不到一天，峰值可能偏低。建議跑過一次平常最重的工作（例如 ComfyUI 產影片、載入大型 LLM）再看。')
    report.reasons = reasons
    return report


def round_gib(value):
    return int(-(-value // (4 * GIB)) * 4 * GIB)  # round up to 4 GB steps


def describe(report, current_size):
    """Text shown when pagefile.sys is selected."""
    lines = []
    files = '、'.join(f'{item.path}（{item.size / GIB:.0f} GB，現用 {item.in_use / GIB:.1f} GB，最高 {item.peak / GIB:.1f} GB）'
                     for item in report.files) or '沒有分頁檔'
    lines.append(f'實體記憶體 {report.ram / GIB:.0f} GB · 目前承諾 {report.commit_total / GIB:.1f} / 上限 {report.commit_limit / GIB:.1f} GB · 分頁檔：{files}')
    lines.append(f'設定方式：{"由 Windows 自動管理（會依需要自己長大）" if report.automatic else "自訂大小"} · 當機傾印：{DUMPS.get(report.dump, report.dump)}')
    lines += report.reasons
    try:
        heavy = top_processes()
    except OSError:
        heavy = []
    if heavy:
        lines.append('目前最佔記憶體的程式：' + '、'.join(f'{name} {size / GIB:.1f} GB' for name, size in heavy))
    gap = current_size - report.suggest_max
    if current_size < report.suggest_min or report.commit_peak > report.ram * 1.5:
        verdict = (f'結論：這個分頁檔有在用，不要縮小或關掉。建議範圍 {report.suggest_min / GIB:.0f}–{report.suggest_max / GIB:.0f} GB，'
                   f'維持「自動管理」就好。真正的解法是加記憶體：峰值需要約 {report.commit_peak / GIB:.0f} GB，'
                   f'實體只有 {report.ram / GIB:.0f} GB（記憶體、硬碟好貴啊！）。')
    elif gap >= 4 * GIB:
        verdict = (f'結論：可以縮小。改成「自訂大小」初始 {report.suggest_min / GIB:.0f} GB、最大 {report.suggest_max / GIB:.0f} GB，'
                   f'約可省下 {gap / GIB:.0f} GB。')
    else:
        verdict = f'結論：目前大小合理（建議 {report.suggest_min / GIB:.0f}–{report.suggest_max / GIB:.0f} GB），不用調整。'
    lines.append(verdict)
    lines.append('設定位置：按「虛擬記憶體設定」→「進階」→「變更」，取消「自動管理」後輸入大小，重新開機生效。'
                 '不要設成 0：記憶體不夠時程式會直接當掉，跑 AI 模型時特別容易發生。')
    return '\n'.join(lines)


def describe_hibernate(report, current_size):
    return '\n'.join((
        f'休眠檔用來在休眠時存下整個記憶體內容，目前 {current_size / GIB:.1f} GB（實體記憶體 {report.ram / GIB:.0f} GB）。',
        '不用「休眠」功能：以系統管理員執行 powercfg /h off，檔案會立刻消失（同時關閉「快速啟動」，開機會慢幾秒）。',
        '只想保留快速啟動：執行 powercfg /h /type reduced，大約縮到一半。',
    ))
