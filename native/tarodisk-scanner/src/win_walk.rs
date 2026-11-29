use std::collections::HashSet;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::time::{Duration, Instant};

use windows_sys::Win32::Foundation::{
    CloseHandle, GetLastError, ERROR_FILE_NOT_FOUND, ERROR_NO_MORE_FILES, HANDLE,
    INVALID_HANDLE_VALUE,
};
use windows_sys::Win32::Storage::FileSystem::{
    CreateFileW, FindClose, FindExInfoBasic, FindExSearchNameMatch, FindFirstFileExW,
    FindNextFileW, GetDriveTypeW, GetFileAttributesExW, GetFileExInfoStandard,
    GetFileInformationByHandle, GetFileInformationByHandleEx, FileAttributeTagInfo,
    BY_HANDLE_FILE_INFORMATION, FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT,
    FILE_ATTRIBUTE_TAG_INFO, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
    FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, FIND_FIRST_EX_LARGE_FETCH,
    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, OPEN_EXISTING, WIN32_FILE_ATTRIBUTE_DATA,
    WIN32_FIND_DATAW,
};
use windows_sys::Win32::System::Ioctl::IOCTL_STORAGE_QUERY_PROPERTY;
use windows_sys::Win32::System::IO::DeviceIoControl;

use crate::classifier::{
    fast_to_lowercase, is_downloads_folder, normal_win_path, split_ext, split_win_parts,
    Classifier, InheritedRoots,
};
use crate::config::{EngineStrings, ScanConfig};
use crate::events::Emitter;
use crate::model::{
    extended_win, filetime_to_ns, is_unsafe_attrs, join_win, plain_win, to_wide_null,
    wide_to_string, FileRow, FolderNode, IssueRow, StringPool, MAX_ISSUES,
};

#[repr(C)]
struct StoragePropertyQuery {
    property_id: u32,
    query_type: u32,
    additional_parameters: [u8; 4],
}

#[repr(C)]
struct DeviceSeekPenaltyDescriptor {
    version: u32,
    size: u32,
    incurs_seek_penalty: u8,
}

#[repr(C)]
#[derive(Copy, Clone)]
struct DiskExtent {
    disk_number: u32,
    _pad: u32,
    starting_offset: i64,
    extent_length: i64,
}

#[repr(C)]
struct VolumeDiskExtents {
    number_of_disk_extents: u32,
    _pad: u32,
    extents: [DiskExtent; 1],
}

fn query_seek_penalty(handle: HANDLE) -> Option<bool> {
    let query = StoragePropertyQuery {
        property_id: 7, // StorageDeviceSeekPenaltyProperty
        query_type: 0,  // PropertyStandardQuery
        additional_parameters: [0; 4],
    };
    let mut desc = DeviceSeekPenaltyDescriptor {
        version: 0,
        size: 0,
        incurs_seek_penalty: 0,
    };
    let mut returned: u32 = 0;
    let ok = unsafe {
        DeviceIoControl(
            handle,
            IOCTL_STORAGE_QUERY_PROPERTY,
            &query as *const _ as *const _,
            std::mem::size_of::<StoragePropertyQuery>() as u32,
            &mut desc as *mut _ as *mut _,
            std::mem::size_of::<DeviceSeekPenaltyDescriptor>() as u32,
            &mut returned,
            std::ptr::null_mut(),
        )
    };
    if ok != 0 && returned as usize >= std::mem::size_of::<DeviceSeekPenaltyDescriptor>() {
        Some(desc.incurs_seek_penalty != 0)
    } else {
        None
    }
}

pub fn detect_storage_kind(path: &str) -> &'static str {
    let abs = plain_win(path);
    if abs.starts_with("\\\\") {
        return "network";
    }
    let bytes = abs.as_bytes();
    if bytes.len() < 2 || bytes[1] != b':' || !bytes[0].is_ascii_alphabetic() {
        return "unknown";
    }
    let root = format!("{}:\\", abs.chars().next().unwrap());
    let wide_root = to_wide_null(&root);
    let drive_type = unsafe { GetDriveTypeW(wide_root.as_ptr()) };
    match drive_type {
        4 => return "network",
        5 => return "optical",
        6 => return "ssd",
        2 | 3 => {}
        _ => return "unknown",
    }

    let device = format!("\\\\.\\{}:", abs.chars().next().unwrap());
    let wide_dev = to_wide_null(&device);
    let handle = unsafe {
        CreateFileW(
            wide_dev.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            0,
            std::ptr::null_mut(),
        )
    };
    let mut seek_penalty = None;
    if handle != INVALID_HANDLE_VALUE && !handle.is_null() {
        seek_penalty = query_seek_penalty(handle);
        if seek_penalty.is_none() {
            let mut extents = VolumeDiskExtents {
                number_of_disk_extents: 0,
                _pad: 0,
                extents: [DiskExtent {
                    disk_number: 0,
                    _pad: 0,
                    starting_offset: 0,
                    extent_length: 0,
                }],
            };
            let mut returned: u32 = 0;
            let ok = unsafe {
                DeviceIoControl(
                    handle,
                    IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS,
                    std::ptr::null(),
                    0,
                    &mut extents as *mut _ as *mut _,
                    std::mem::size_of::<VolumeDiskExtents>() as u32,
                    &mut returned,
                    std::ptr::null_mut(),
                )
            };
            if ok != 0 && extents.number_of_disk_extents >= 1 {
                let phys = format!("\\\\.\\PhysicalDrive{}", extents.extents[0].disk_number);
                let wide_phys = to_wide_null(&phys);
                let ph = unsafe {
                    CreateFileW(
                        wide_phys.as_ptr(),
                        0,
                        FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                        std::ptr::null(),
                        OPEN_EXISTING,
                        0,
                        std::ptr::null_mut(),
                    )
                };
                if ph != INVALID_HANDLE_VALUE && !ph.is_null() {
                    seek_penalty = query_seek_penalty(ph);
                    unsafe { CloseHandle(ph) };
                }
            }
        }
        unsafe { CloseHandle(handle) };
    }
    match seek_penalty {
        Some(true) => "hdd",
        Some(false) => {
            if drive_type == 3 {
                "ssd"
            } else {
                "removable"
            }
        }
        None => {
            if drive_type == 2 {
                "removable"
            } else {
                "unknown"
            }
        }
    }
}

pub fn scan_worker_count(path: &str) -> usize {
    let cpus = std::thread::available_parallelism()
        .map(|n| n.get())
        .unwrap_or(4);
    match detect_storage_kind(path) {
        "ssd" => (cpus * 2).clamp(4, 16),
        "hdd" => 2,
        "optical" => 1,
        "network" => 4,
        "removable" => cpus.clamp(4, 6),
        _ => cpus.clamp(4, 8),
    }
}

fn read_reparse_tag_handle(ext_path: &str) -> u32 {
    let wide = to_wide_null(ext_path);
    let handle = unsafe {
        CreateFileW(
            wide.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        return 0;
    }
    let mut info = FILE_ATTRIBUTE_TAG_INFO {
        FileAttributes: 0,
        ReparseTag: 0,
    };
    let ok = unsafe {
        GetFileInformationByHandleEx(
            handle,
            FileAttributeTagInfo,
            &mut info as *mut _ as *mut _,
            std::mem::size_of::<FILE_ATTRIBUTE_TAG_INFO>() as u32,
        )
    };
    unsafe { CloseHandle(handle) };
    if ok != 0 {
        info.ReparseTag
    } else {
        0
    }
}

fn check_single_path_dir(path: &str) -> Result<(u32, u32), std::io::Error> {
    let ext = extended_win(path);
    let wide = to_wide_null(&ext);
    let mut attr_data: WIN32_FILE_ATTRIBUTE_DATA = unsafe { std::mem::zeroed() };
    let ok = unsafe {
        GetFileAttributesExW(
            wide.as_ptr(),
            GetFileExInfoStandard,
            &mut attr_data as *mut _ as *mut _,
        )
    };
    if ok == 0 {
        return Err(std::io::Error::from_raw_os_error(unsafe { GetLastError() } as i32));
    }
    let attrs = attr_data.dwFileAttributes;
    let tag = if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
        read_reparse_tag_handle(&ext)
    } else {
        0
    };
    Ok((attrs, tag))
}

pub fn check_root_accessible(root: &str, strings: &EngineStrings) -> Result<(), String> {
    let parts = split_win_parts(root);
    if parts.is_empty() {
        return Err(strings.err_need_dir.clone());
    }
    // Check ancestors from drive root up to parent
    let mut cur = parts[0].to_string();
    for seg in &parts[1..] {
        match check_single_path_dir(&cur) {
            Ok((attrs, tag)) => {
                if is_unsafe_attrs(attrs, tag) || (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 {
                    return Err(strings.err_skip_parent_tpl.replace("{path}", &cur));
                }
            }
            Err(e) => return Err(e.to_string()),
        }
        cur = join_win(&cur, seg);
    }
    match check_single_path_dir(root) {
        Ok((attrs, tag)) => {
            if is_unsafe_attrs(attrs, tag) {
                Err(strings.err_skip_item_tpl.replace("{path}", root))
            } else if (attrs & FILE_ATTRIBUTE_DIRECTORY) == 0 {
                Err(strings.err_need_dir.clone())
            } else {
                Ok(())
            }
        }
        Err(e) => Err(e.to_string()),
    }
}

pub fn format_link_reason(path: &str, attrs: u32, is_dir: bool, strings: &EngineStrings) -> String {
    const REPARSE: u32 = 0x400;
    if (attrs & REPARSE) != 0 {
        let ext = extended_win(path);
        let target = std::fs::read_link(&ext)
            .ok()
            .map(|t| plain_win(&t.to_string_lossy()));
        let kind = if is_dir {
            &strings.link_dir
        } else {
            &strings.link_file
        };
        if let Some(t) = target {
            strings
                .link_with_target_tpl
                .replace("{kind}", kind)
                .replace("{target}", &t)
        } else {
            strings.link_no_target_tpl.replace("{kind}", kind)
        }
    } else {
        strings.link_cloud.clone()
    }
}

pub fn live_check_reparse_or_recall(path: &str) -> Result<(u32, u32, bool, i64, i64, i64, u64), std::io::Error> {
    let ext = extended_win(path);
    let wide = to_wide_null(&ext);
    let handle = unsafe {
        CreateFileW(
            wide.as_ptr(),
            0,
            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
            std::ptr::null(),
            OPEN_EXISTING,
            FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
            std::ptr::null_mut(),
        )
    };
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        return Err(std::io::Error::from_raw_os_error(unsafe { GetLastError() } as i32));
    }
    let mut info: BY_HANDLE_FILE_INFORMATION = unsafe { std::mem::zeroed() };
    let ok = unsafe { GetFileInformationByHandle(handle, &mut info) };
    let err = if ok == 0 {
        Some(unsafe { GetLastError() } as i32)
    } else {
        None
    };
    let mut tag_info = FILE_ATTRIBUTE_TAG_INFO {
        FileAttributes: 0,
        ReparseTag: 0,
    };
    let tag_ok = if (info.dwFileAttributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
        unsafe {
            GetFileInformationByHandleEx(
                handle,
                FileAttributeTagInfo,
                &mut tag_info as *mut _ as *mut _,
                std::mem::size_of::<FILE_ATTRIBUTE_TAG_INFO>() as u32,
            )
        }
    } else {
        0
    };
    unsafe { CloseHandle(handle) };
    if let Some(code) = err {
        return Err(std::io::Error::from_raw_os_error(code));
    }
    let is_dir = (info.dwFileAttributes & FILE_ATTRIBUTE_DIRECTORY) != 0;
    let size = ((info.nFileSizeHigh as i64) << 32) | (info.nFileSizeLow as i64);
    let mtime = filetime_to_ns(
        ((info.ftLastWriteTime.dwHighDateTime as u64) << 32)
            | (info.ftLastWriteTime.dwLowDateTime as u64),
    );
    let ctime = filetime_to_ns(
        ((info.ftCreationTime.dwHighDateTime as u64) << 32)
            | (info.ftCreationTime.dwLowDateTime as u64),
    );
    let ino = ((info.nFileIndexHigh as u64) << 32) | (info.nFileIndexLow as u64);
    let tag = if tag_ok != 0 { tag_info.ReparseTag } else { 0 };
    Ok((info.dwFileAttributes, tag, is_dir, size, mtime, ctime, ino))
}

struct DirTask {
    folder_idx: u32,
    depth: u16,
    path: String,
    inherited: InheritedRoots,
    orig_parts: Vec<String>,
    lower_parts: Vec<String>,
}

struct WalkFolderSlot {
    path: String,
    parent: Option<String>,
    parent_idx: Option<usize>,
    depth: u16,
    direct_size: i64,
    direct_count: i64,
    is_downloads: bool,
}

struct WorkerOutput {
    pool: StringPool,
    files: Vec<FileRow>,
    issues: Vec<IssueRow>,
    skipped: i64,
}

struct SharedQueue {
    stack: Vec<DirTask>,
    folders: Vec<WalkFolderSlot>,
    active: usize,
}

pub fn walk_root(
    root: &str,
    classifier: &Classifier,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
    config: &ScanConfig,
    cancel: &AtomicBool,
    emitter: &Emitter,
    global_count: &AtomicI64,
    global_bytes: &AtomicI64,
    global_skipped: &AtomicI64,
    out_folders: &mut Vec<FolderNode>,
    out_files: &mut Vec<FileRow>,
    out_pool: &mut StringPool,
    out_issues: &mut Vec<IssueRow>,
) -> (i64, i64, i64) {
    let n_workers = scan_worker_count(root);
    let init_roots = classifier.roots_from_scratch(root);
    let init_orig: Vec<String> = split_win_parts(root)
        .into_iter()
        .map(str::to_string)
        .collect();
    let init_lower: Vec<String> = init_orig.iter().skip(1).map(|s| s.to_lowercase()).collect();

    let shared = Arc::new((
        Mutex::new(SharedQueue {
            stack: vec![DirTask {
                folder_idx: 0,
                depth: 0,
                path: root.to_string(),
                inherited: init_roots,
                orig_parts: init_orig,
                lower_parts: init_lower,
            }],
            folders: vec![WalkFolderSlot {
                path: root.to_string(),
                parent: None,
                parent_idx: None,
                depth: 0,
                direct_size: 0,
                direct_count: 0,
                is_downloads: false,
            }],
            active: 0,
        }),
        Condvar::new(),
    ));

    let last_emit = Arc::new(Mutex::new(Instant::now() - Duration::from_secs(1)));
    let outputs: Mutex<Vec<WorkerOutput>> = Mutex::new(Vec::with_capacity(n_workers));

    std::thread::scope(|scope| {
        for _ in 0..n_workers {
            let shared = &shared;
            let last_emit = &last_emit;
            let outputs = &outputs;
            scope.spawn(move || {
                let mut local_pool = StringPool::new();
                let mut local_files: Vec<FileRow> = Vec::with_capacity(8192);
                let mut local_issues: Vec<IssueRow> = Vec::new();
                let mut local_skipped: i64 = 0;

                loop {
                    if cancel.load(Ordering::Relaxed) {
                        break;
                    }
                    let task = {
                        let (lock, cvar) = &**shared;
                        let mut state = lock.lock().unwrap();
                        while state.stack.is_empty()
                            && state.active > 0
                            && !cancel.load(Ordering::Relaxed)
                        {
                            let (g, _) = cvar.wait_timeout(state, Duration::from_millis(50)).unwrap();
                            state = g;
                        }
                        if cancel.load(Ordering::Relaxed) || state.stack.is_empty() {
                            break;
                        }
                        let t = state.stack.pop().unwrap();
                        state.active += 1;
                        t
                    };

                    let info = classifier.build_folder_info_with_roots(
                        task.inherited.clone(),
                        &task.orig_parts,
                        &task.lower_parts,
                    );

                    let mut dir_size: i64 = 0;
                    let mut dir_count: i64 = 0;
                    struct SubCandidate {
                        path: String,
                        name: String,
                        lower_name: String,
                    }
                    let mut subdirs: Vec<SubCandidate> = Vec::new();

                    let pattern = extended_win(&join_win(&task.path, "*"));
                    let wide_pattern = to_wide_null(&pattern);
                    let mut data: WIN32_FIND_DATAW = unsafe { std::mem::zeroed() };
                    let find_handle = unsafe {
                        FindFirstFileExW(
                            wide_pattern.as_ptr(),
                            FindExInfoBasic,
                            &mut data as *mut _ as *mut _,
                            FindExSearchNameMatch,
                            std::ptr::null(),
                            FIND_FIRST_EX_LARGE_FETCH,
                        )
                    };

                    if find_handle == INVALID_HANDLE_VALUE || find_handle.is_null() {
                        let err_code = unsafe { GetLastError() };
                        if err_code != ERROR_FILE_NOT_FOUND {
                            let err = std::io::Error::from_raw_os_error(err_code as i32);
                            local_skipped += 1;
                            if global_skipped.fetch_add(1, Ordering::Relaxed) < MAX_ISSUES as i64 {
                                local_issues.push(IssueRow {
                                    path: task.path.clone(),
                                    reason: err.to_string(),
                                    block: -1,
                                });
                            }
                        }
                    } else {
                        loop {
                            if cancel.load(Ordering::Relaxed) {
                                break;
                            }
                            let name = wide_to_string(&data.cFileName);
                            if name != "." && name != ".." {
                                let lower_name = fast_to_lowercase(&name);
                                let entry_path = join_win(&task.path, &name);
                                if lower_name == "$recycle.bin"
                                    || lower_name == "system volume information"
                                {
                                    local_skipped += 1;
                                    if global_skipped.fetch_add(1, Ordering::Relaxed)
                                        < MAX_ISSUES as i64
                                    {
                                        local_issues.push(IssueRow {
                                            path: entry_path,
                                            reason: config.strings.win_managed.clone(),
                                            block: -1,
                                        });
                                    }
                                } else if excluded_names.contains(&lower_name)
                                    && exclusions.contains(&normal_win_path(&entry_path))
                                {
                                    // Excluded
                                } else {
                                    let attrs = data.dwFileAttributes;
                                    let is_dir = (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0;
                                    let tag = if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
                                        data.dwReserved0
                                    } else {
                                        0
                                    };
                                    if is_unsafe_attrs(attrs, tag) {
                                        local_skipped += 1;
                                        if global_skipped.fetch_add(1, Ordering::Relaxed)
                                            < MAX_ISSUES as i64
                                        {
                                            local_issues.push(IssueRow {
                                                path: entry_path.clone(),
                                                reason: format_link_reason(
                                                    &entry_path,
                                                    attrs,
                                                    is_dir,
                                                    &config.strings,
                                                ),
                                                block: -1,
                                            });
                                        }
                                    } else if is_dir {
                                        subdirs.push(SubCandidate {
                                            path: entry_path,
                                            name,
                                            lower_name,
                                        });
                                    } else {
                                        let sz = ((data.nFileSizeHigh as i64) << 32)
                                            | (data.nFileSizeLow as i64);
                                        let mtime = filetime_to_ns(
                                            ((data.ftLastWriteTime.dwHighDateTime as u64) << 32)
                                                | (data.ftLastWriteTime.dwLowDateTime as u64),
                                        );
                                        let ctime = filetime_to_ns(
                                            ((data.ftCreationTime.dwHighDateTime as u64) << 32)
                                                | (data.ftCreationTime.dwLowDateTime as u64),
                                        );
                                        let ext = split_ext(&lower_name);
                                        let (kind, what, advice, reason, _) = classifier.judge(
                                            &name,
                                            &lower_name,
                                            ext,
                                            sz,
                                            mtime,
                                            &info,
                                        );
                                        let what_id = local_pool.intern_str(what.as_ref());
                                        let reason_id = local_pool.intern_str(reason.as_ref());
                                        local_files.push(FileRow {
                                            folder_idx: task.folder_idx,
                                            name: name.into_boxed_str(),
                                            ext: ext.to_string().into_boxed_str(),
                                            kind,
                                            advice,
                                            what_id,
                                            reason_id,
                                            size: sz,
                                            mtime,
                                            ctime,
                                            block: -1,
                                        });
                                        dir_size += sz;
                                        dir_count += 1;
                                    }
                                }
                            }
                            let next_ok = unsafe {
                                FindNextFileW(find_handle, &mut data as *mut _ as *mut _)
                            };
                            if next_ok == 0 {
                                let err_code = unsafe { GetLastError() };
                                if err_code != ERROR_NO_MORE_FILES {
                                    let err = std::io::Error::from_raw_os_error(err_code as i32);
                                    local_skipped += 1;
                                    if global_skipped.fetch_add(1, Ordering::Relaxed)
                                        < MAX_ISSUES as i64
                                    {
                                        local_issues.push(IssueRow {
                                            path: task.path.clone(),
                                            reason: err.to_string(),
                                            block: -1,
                                        });
                                    }
                                }
                                break;
                            }
                        }
                        unsafe { FindClose(find_handle) };
                    }

                    let c = global_count.fetch_add(dir_count, Ordering::Relaxed) + dir_count;
                    let b = global_bytes.fetch_add(dir_size, Ordering::Relaxed) + dir_size;
                    if let Ok(mut guard) = last_emit.try_lock() {
                        let now = Instant::now();
                        if now.duration_since(*guard) >= Duration::from_millis(200) {
                            *guard = now;
                            let s = global_skipped.load(Ordering::Relaxed);
                            emitter.progress(c, b, s, &task.path);
                        }
                    }

                    let info_is_dl = is_downloads_folder(&info);
                    {
                        let (lock, cvar) = &**shared;
                        let mut state = lock.lock().unwrap();
                        {
                            let slot = &mut state.folders[task.folder_idx as usize];
                            slot.direct_size = dir_size;
                            slot.direct_count = dir_count;
                            slot.is_downloads = info_is_dl;
                        }
                        if !subdirs.is_empty() && !cancel.load(Ordering::Relaxed) {
                            let child_depth = task.depth + 1;
                            let parent_idx = Some(task.folder_idx as usize);
                            let mut to_push = Vec::with_capacity(subdirs.len());
                            for sub in subdirs {
                                let child_norm = normal_win_path(&sub.path);
                                let child_roots =
                                    classifier.inherit_roots(&task.inherited, &child_norm);
                                let mut orig = task.orig_parts.clone();
                                orig.push(sub.name);
                                let mut lower = task.lower_parts.clone();
                                lower.push(sub.lower_name);
                                let idx = state.folders.len() as u32;
                                state.folders.push(WalkFolderSlot {
                                    path: sub.path.clone(),
                                    parent: Some(task.path.clone()),
                                    parent_idx,
                                    depth: child_depth,
                                    direct_size: 0,
                                    direct_count: 0,
                                    is_downloads: false,
                                });
                                to_push.push(DirTask {
                                    folder_idx: idx,
                                    depth: child_depth,
                                    path: sub.path,
                                    inherited: child_roots,
                                    orig_parts: orig,
                                    lower_parts: lower,
                                });
                            }
                            state.stack.extend(to_push);
                        }
                        state.active -= 1;
                        cvar.notify_all();
                    }
                }

                outputs.lock().unwrap().push(WorkerOutput {
                    pool: local_pool,
                    files: local_files,
                    issues: local_issues,
                    skipped: local_skipped,
                });
            });
        }
    });

    // Merge folders and compute O(N) bottom-up folder rollup by depth bucket
    let folder_base = out_folders.len() as u32;
    let queue_state = Arc::try_unwrap(shared)
        .ok()
        .unwrap()
        .0
        .into_inner()
        .unwrap();
    let slots = queue_state.folders;
    let max_depth = slots.iter().map(|s| s.depth).max().unwrap_or(0) as usize;
    let mut by_depth: Vec<Vec<usize>> = vec![Vec::new(); max_depth + 1];
    let mut rolled_size: Vec<i64> = Vec::with_capacity(slots.len());
    let mut rolled_count: Vec<i64> = Vec::with_capacity(slots.len());
    for (i, slot) in slots.iter().enumerate() {
        rolled_size.push(slot.direct_size);
        rolled_count.push(slot.direct_count);
        by_depth[slot.depth as usize].push(i);
    }
    for d in (1..=max_depth).rev() {
        for &idx in &by_depth[d] {
            if let Some(pidx) = slots[idx].parent_idx {
                rolled_size[pidx] += rolled_size[idx];
                rolled_count[pidx] += rolled_count[idx];
            }
        }
    }
    let root_total_bytes = rolled_size.first().copied().unwrap_or(0);
    let root_total_files = rolled_count.first().copied().unwrap_or(0);
    for (i, slot) in slots.into_iter().enumerate() {
        out_folders.push(FolderNode {
            path: slot.path,
            parent: slot.parent,
            size: rolled_size[i],
            count: rolled_count[i],
            depth: slot.depth,
            is_downloads: slot.is_downloads,
        });
    }

    let mut root_skipped = 0i64;
    for w in outputs.into_inner().unwrap() {
        root_skipped += w.skipped;
        let remap: Vec<u32> = w
            .pool
            .as_slice()
            .iter()
            .map(|s| out_pool.intern_str(s))
            .collect();
        for mut f in w.files {
            f.folder_idx += folder_base;
            f.what_id = remap[f.what_id as usize];
            f.reason_id = remap[f.reason_id as usize];
            out_files.push(f);
        }
        for issue in w.issues {
            if out_issues.len() < MAX_ISSUES {
                out_issues.push(issue);
            }
        }
    }
    (root_total_files, root_total_bytes, root_skipped)
}
