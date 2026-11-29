mod classifier;
mod config;
mod db;
mod events;
mod fast_tools;
mod incremental;
mod mft;
mod model;
mod win_walk;

use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::{self, BufRead};
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};
use std::sync::Arc;
use std::time::Instant;

use serde_json::json;

use crate::classifier::{normal_win_path, split_win_parts, Classifier};
use crate::config::ScanConfig;
use crate::db::{seal_path_for, write_full_db, write_preview_db};
use crate::events::Emitter;
use crate::mft::{build_full_mft_inventory, open_volume_mft, read_and_parse_mft, MftError};
use crate::model::{FileRow, FolderNode, IssueRow, ScanResult, StringPool, MAX_ISSUES};
use crate::win_walk::{check_root_accessible, walk_root};

fn is_drive_root(path: &str) -> bool {
    let b = path.as_bytes();
    b.len() == 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && (b[2] == b'\\' || b[2] == b'/')
}

fn clean_partials(config: &ScanConfig) {
    let _ = fs::remove_file(&config.destination);
    let _ = fs::remove_file(seal_path_for(&config.destination));
    for sfx in ["-wal", "-shm", "-journal"] {
        let _ = fs::remove_file(format!("{}{}", config.destination, sfx));
    }
    if let Some(ref p) = config.preview_db {
        let _ = fs::remove_file(p);
    }
}

fn within_selected(loc: &str, prev: &str) -> bool {
    crate::classifier::within_norm(loc, prev)
}

fn select_roots(roots: &[String]) -> Vec<String> {
    let mut map: HashMap<String, String> = HashMap::new();
    for r in roots {
        let abs = crate::model::plain_win(r);
        let norm = normal_win_path(&abs);
        map.insert(norm, abs);
    }
    let mut pairs: Vec<(String, String)> = map.into_iter().collect();
    pairs.sort_by_key(|(n, _)| n.len());
    let mut selected_norms: Vec<String> = Vec::new();
    let mut out: Vec<String> = Vec::new();
    for (norm, abs) in pairs {
        if !selected_norms.iter().any(|prev| within_selected(&norm, prev)) {
            selected_norms.push(norm);
            out.push(abs);
        }
    }
    out
}

fn spawn_stdin_cancel_watcher(cancel: Arc<AtomicBool>, watch_eof: bool) {
    std::thread::spawn(move || {
        let stdin = io::stdin();
        let mut line = String::new();
        let mut locked = stdin.lock();
        loop {
            line.clear();
            match locked.read_line(&mut line) {
                Ok(0) => {
                    if watch_eof {
                        cancel.store(true, Ordering::Relaxed);
                    }
                    break;
                }
                Ok(_) => {
                    if line.trim().eq_ignore_ascii_case("cancel") {
                        cancel.store(true, Ordering::Relaxed);
                        break;
                    }
                }
                Err(_) => break,
            }
        }
    });
}

fn run() -> i32 {
    let args: Vec<String> = std::env::args().collect();
    if args.iter().any(|a| a == "--version") {
        println!("tarodisk-scanner {}", env!("CARGO_PKG_VERSION"));
        return 0;
    }

    let mut config_path: Option<String> = None;
    let mut measure_path: Option<String> = None;
    let mut projects_path: Option<String> = None;
    let mut watch_eof = false;
    let mut i = 1;
    while i < args.len() {
        if args[i] == "--config" && i + 1 < args.len() {
            config_path = Some(args[i + 1].clone());
            i += 2;
        } else if args[i] == "--measure-dirs" && i + 1 < args.len() {
            measure_path = Some(args[i + 1].clone());
            i += 2;
        } else if args[i] == "--scan-projects" && i + 1 < args.len() {
            projects_path = Some(args[i + 1].clone());
            i += 2;
        } else if args[i] == "--watch-stdin-eof" {
            watch_eof = true;
            i += 1;
        } else {
            i += 1;
        }
    }

    if let Some(p) = measure_path {
        let cancel = Arc::new(AtomicBool::new(false));
        spawn_stdin_cancel_watcher(Arc::clone(&cancel), watch_eof);
        return fast_tools::run_measure_dirs(&p, &cancel);
    }
    if let Some(p) = projects_path {
        let cancel = Arc::new(AtomicBool::new(false));
        spawn_stdin_cancel_watcher(Arc::clone(&cancel), watch_eof);
        return fast_tools::run_scan_projects(&p, &cancel);
    }

    let config_raw = match config_path {
        Some(p) => match fs::read_to_string(&p) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("Failed to read config: {}", e);
                return 1;
            }
        },
        None => {
            let mut buf = String::new();
            if let Err(e) = io::stdin().read_line(&mut buf) {
                eprintln!("Failed to read config from stdin: {}", e);
                return 1;
            }
            buf
        }
    };

    let mut config: ScanConfig = match serde_json::from_str(&config_raw) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("Invalid config JSON: {}", e);
            return 1;
        }
    };

    let selected_roots = select_roots(&config.roots);
    config.roots = selected_roots.clone();

    let mut exclusions: HashSet<String> = HashSet::new();
    let mut excluded_names: HashSet<String> = HashSet::new();
    for ex in &config.exclusions {
        let norm = normal_win_path(ex);
        if let Some(last) = split_win_parts(&norm).last() {
            excluded_names.insert((*last).to_string());
        }
        exclusions.insert(norm);
    }
    let mut sorted_exclusions: Vec<String> = exclusions.iter().cloned().collect();
    sorted_exclusions.sort();

    let cancel = Arc::new(AtomicBool::new(false));
    {
        let cancel_flag = Arc::clone(&cancel);
        std::thread::spawn(move || {
            let stdin = io::stdin();
            for line in stdin.lock().lines() {
                match line {
                    Ok(l) => {
                        if l.trim() == "cancel" {
                            cancel_flag.store(true, Ordering::Relaxed);
                            break;
                        }
                    }
                    Err(_) => break,
                }
            }
            if watch_eof {
                cancel_flag.store(true, Ordering::Relaxed);
            }
        });
    }

    let emitter = Emitter::new();
    let overall_started = Instant::now();
    let classifier = Classifier::new(&config.policy, config.now_ns);
    let mut methods: HashMap<String, String> = HashMap::new();

    // Fast path: damage-proof incremental MFT scan for single fixed drive
    if config.fast && selected_roots.len() == 1 && is_drive_root(&selected_roots[0]) {
        let root = &selected_roots[0];
        if let Err(err_msg) = check_root_accessible(root, &config.strings) {
            let _ = err_msg; // handled below in main loop cleanly if inaccessible
        } else {
            let root_started = Instant::now();
            if config.trace {
                emitter.emit("root_start", json!({ "root": root }));
            }
            if config.previous_db.is_some() {
                emitter.stage(root, &config.strings.method_mft_opening, false);
                match incremental::try_incremental_mft_scan(
                    root,
                    &classifier,
                    &exclusions,
                    &excluded_names,
                    &sorted_exclusions,
                    &config,
                    &cancel,
                    &emitter,
                ) {
                    Ok(Some(outcome)) => {
                        methods.insert(root.clone(), config.strings.method_mft_fast.clone());
                        if config.trace {
                            emitter.emit(
                                "method",
                                json!({
                                    "root": root,
                                    "method": "mft",
                                    "detail": &config.strings.method_mft_fast,
                                }),
                            );
                            emitter.emit(
                                "root_done",
                                json!({
                                    "root": root,
                                    "files": outcome.files,
                                    "skipped": outcome.skipped,
                                    "seconds": root_started.elapsed().as_secs_f64(),
                                    "file_insert_batches": 1,
                                }),
                            );
                        }
                        emitter.emit(
                            "complete",
                            json!({
                                "files": outcome.files,
                                "bytes": outcome.bytes,
                                "skipped": outcome.skipped,
                                "seconds": overall_started.elapsed().as_secs_f64(),
                                "methods": methods,
                                "incremental": true,
                                "hit_blocks": outcome.hit_blocks,
                                "changed_blocks": outcome.changed_blocks,
                            }),
                        );
                        return 0;
                    }
                    Ok(None) => {
                        // Fall through to clean full MFT scan
                    }
                    Err(MftError::Cancelled) => {
                        clean_partials(&config);
                        emitter.emit("cancelled", json!({}));
                        return 2;
                    }
                    Err(MftError::Unsupported(_)) | Err(MftError::Os(_, _)) => {
                        // Fall through to full scan (which will fallback to win_walk for this error)
                    }
                }
            }
        }
    }

    let mut out_pool = StringPool::new();
    let mut out_folders: Vec<FolderNode> = Vec::new();
    let mut out_files: Vec<FileRow> = Vec::new();
    let mut out_issues: Vec<IssueRow> = Vec::new();
    let mut total_files: i64 = 0;
    let mut total_bytes: i64 = 0;
    let mut total_skipped: i64 = 0;
    let mut single_mft_cache = None;

    for root in &selected_roots {
        if cancel.load(Ordering::Relaxed) {
            clean_partials(&config);
            emitter.emit("cancelled", json!({}));
            return 2;
        }
        let root_started = Instant::now();
        if config.trace {
            emitter.emit("root_start", json!({ "root": root }));
        }
        if let Err(err_msg) = check_root_accessible(root, &config.strings) {
            total_skipped += 1;
            if out_issues.len() < MAX_ISSUES {
                out_issues.push(IssueRow {
                    path: root.clone(),
                    reason: err_msg.clone(),
                    block: -1,
                });
            }
            if config.trace {
                emitter.emit("root_skipped", json!({ "root": root, "reason": err_msg }));
            }
            continue;
        }
        if exclusions.contains(&normal_win_path(root)) {
            let reason = config.strings.err_need_dir.clone();
            total_skipped += 1;
            if out_issues.len() < MAX_ISSUES {
                out_issues.push(IssueRow {
                    path: root.clone(),
                    reason: reason.clone(),
                    block: -1,
                });
            }
            if config.trace {
                emitter.emit("root_skipped", json!({ "root": root, "reason": reason }));
            }
            continue;
        }

        let mut used_mft = false;
        let mut method_detail = config.strings.method_standard.clone();

        if config.fast && is_drive_root(root) {
            emitter.stage(root, &config.strings.method_mft_opening, false);
            let mft_t0 = Instant::now();
            match open_volume_mft(root, &config.strings) {
                Ok(vol) => {
                    match read_and_parse_mft(
                        root,
                        &vol,
                        None,
                        None,
                        &cancel,
                        &emitter,
                        &config.strings,
                    ) {
                        Ok(parsed) => {
                            if config.trace {
                                let el = mft_t0.elapsed().as_secs_f64();
                                emitter.emit(
                                    "mft_attempt",
                                    json!({
                                        "root": root,
                                        "seconds": el,
                                        "read_seconds": parsed.read_seconds,
                                        "read_bytes": parsed.read_bytes,
                                        "setup_parse_build_seconds": el - parsed.read_seconds,
                                    }),
                                );
                            }
                            let walk_t0 = Instant::now();
                            let skipped_before = total_skipped;
                            match build_full_mft_inventory(
                                root,
                                parsed,
                                &classifier,
                                &exclusions,
                                &excluded_names,
                                &config,
                                &cancel,
                                &emitter,
                                &mut out_folders,
                                &mut out_files,
                                &mut out_pool,
                                &mut out_issues,
                                &mut total_skipped,
                            ) {
                                Ok((r_files, r_bytes, mft_cache_data)) => {
                                    used_mft = true;
                                    method_detail = config.strings.method_mft_fast.clone();
                                    total_files += r_files;
                                    total_bytes += r_bytes;
                                    if selected_roots.len() == 1 {
                                        single_mft_cache = Some(mft_cache_data);
                                    }
                                    if config.trace {
                                        emitter.emit(
                                            "method",
                                            json!({ "root": root, "method": "mft", "detail": method_detail }),
                                        );
                                        emitter.emit(
                                            "root_done",
                                            json!({
                                                "root": root,
                                                "files": r_files,
                                                "skipped": total_skipped - skipped_before,
                                                "seconds": root_started.elapsed().as_secs_f64(),
                                                "walk_classify_write_seconds": walk_t0.elapsed().as_secs_f64(),
                                                "file_insert_batches": 1,
                                            }),
                                        );
                                    }
                                }
                                Err(MftError::Cancelled) => {
                                    clean_partials(&config);
                                    emitter.emit("cancelled", json!({}));
                                    return 2;
                                }
                                Err(MftError::Unsupported(reason)) => {
                                    method_detail = config
                                        .strings
                                        .method_standard_reason_tpl
                                        .replace("{reason}", &reason);
                                }
                                Err(MftError::Os(code, err)) => {
                                    let reason = if code == 5 || code == 1314 {
                                        config.strings.method_mft_admin.clone()
                                    } else {
                                        config
                                            .strings
                                            .method_mft_read_err_tpl
                                            .replace("{err}", &if code != 0 { code.to_string() } else { err })
                                    };
                                    method_detail = config
                                        .strings
                                        .method_standard_reason_tpl
                                        .replace("{reason}", &reason);
                                }
                            }
                        }
                        Err(MftError::Cancelled) => {
                            clean_partials(&config);
                            emitter.emit("cancelled", json!({}));
                            return 2;
                        }
                        Err(MftError::Unsupported(reason)) => {
                            method_detail = config
                                .strings
                                .method_standard_reason_tpl
                                .replace("{reason}", &reason);
                        }
                        Err(MftError::Os(code, err)) => {
                            let reason = if code == 5 || code == 1314 {
                                config.strings.method_mft_admin.clone()
                            } else {
                                config
                                    .strings
                                    .method_mft_read_err_tpl
                                    .replace("{err}", &if code != 0 { code.to_string() } else { err })
                            };
                            method_detail = config
                                .strings
                                .method_standard_reason_tpl
                                .replace("{reason}", &reason);
                        }
                    }
                }
                Err(MftError::Unsupported(reason)) => {
                    method_detail = config
                        .strings
                        .method_standard_reason_tpl
                        .replace("{reason}", &reason);
                }
                Err(MftError::Os(code, err)) => {
                    let reason = if code == 5 || code == 1314 {
                        config.strings.method_mft_admin.clone()
                    } else {
                        config
                            .strings
                            .method_mft_read_err_tpl
                            .replace("{err}", &if code != 0 { code.to_string() } else { err })
                    };
                    method_detail = config
                        .strings
                        .method_standard_reason_tpl
                        .replace("{reason}", &reason);
                }
                Err(MftError::Cancelled) => {
                    clean_partials(&config);
                    emitter.emit("cancelled", json!({}));
                    return 2;
                }
            }
        } else if config.fast {
            method_detail = config.strings.method_mft_ntfs_only.clone();
        }

        if !used_mft {
            emitter.stage(root, &method_detail, true);
            if config.trace {
                emitter.emit(
                    "method",
                    json!({ "root": root, "method": "directory", "detail": method_detail }),
                );
            }
            let walk_t0 = Instant::now();
            let gc = AtomicI64::new(total_files);
            let gb = AtomicI64::new(total_bytes);
            let gs = AtomicI64::new(total_skipped);
            let (rf, rb, rs) = walk_root(
                root,
                &classifier,
                &exclusions,
                &excluded_names,
                &config,
                &cancel,
                &emitter,
                &gc,
                &gb,
                &gs,
                &mut out_folders,
                &mut out_files,
                &mut out_pool,
                &mut out_issues,
            );
            if cancel.load(Ordering::Relaxed) {
                clean_partials(&config);
                emitter.emit("cancelled", json!({}));
                return 2;
            }
            total_files += rf;
            total_bytes += rb;
            total_skipped += rs;
            if config.trace {
                emitter.emit(
                    "root_done",
                    json!({
                        "root": root,
                        "files": rf,
                        "skipped": rs,
                        "seconds": root_started.elapsed().as_secs_f64(),
                        "walk_classify_write_seconds": walk_t0.elapsed().as_secs_f64(),
                        "file_insert_batches": 1,
                    }),
                );
            }
        }
        methods.insert(root.clone(), method_detail);
    }

    if cancel.load(Ordering::Relaxed) {
        clean_partials(&config);
        emitter.emit("cancelled", json!({}));
        return 2;
    }

    let result = ScanResult {
        pool: out_pool,
        folders: out_folders,
        files: out_files,
        issues: out_issues,
        total_skipped,
        total_files,
        total_bytes,
        mft_cache: single_mft_cache,
    };

    if let Some(ref preview_path) = config.preview_db {
        emitter.phase("preview");
        if let Ok(stats) =
            write_preview_db(preview_path, &result, config.schema_version, config.now_ns)
        {
            emitter.preview_ready(
                preview_path,
                overall_started.elapsed().as_secs_f64(),
                &stats,
                &methods,
            );
        }
    }

    if cancel.load(Ordering::Relaxed) {
        clean_partials(&config);
        emitter.emit("cancelled", json!({}));
        return 2;
    }

    if let Err(err) = write_full_db(
        &config.destination,
        &result,
        &config,
        &sorted_exclusions,
        &cancel,
        &emitter,
    ) {
        clean_partials(&config);
        if err == "cancelled" || cancel.load(Ordering::Relaxed) {
            emitter.emit("cancelled", json!({}));
            return 2;
        }
        emitter.emit("error", json!({ "detail": err }));
        return 1;
    }

    emitter.emit(
        "complete",
        json!({
            "files": total_files,
            "bytes": total_bytes,
            "skipped": total_skipped,
            "seconds": overall_started.elapsed().as_secs_f64(),
            "methods": methods,
            "incremental": false,
        }),
    );
    0
}

fn main() {
    std::process::exit(run());
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::classifier::split_ext;
    use crate::db::{decode_dirs_bin, encode_dirs_bin, seal_file, verify_and_copy_sealed_db};
    use crate::mft::{
        fix_record, is_safe_filename, parse_attribute_list_data_records, parse_mft_runs,
        parse_raw_record, stitch_mft_run_segments,
    };
    use crate::model::{filetime_to_ns, is_unsafe_attrs, CachedDirEntry};
    use std::io::Write;

    #[test]
    fn test_split_ext_matches_python() {
        assert_eq!(split_ext("foo.txt"), ".txt");
        assert_eq!(split_ext("foo.tar.gz"), ".gz");
        assert_eq!(split_ext(".gitignore"), "");
        assert_eq!(split_ext("..hidden"), "");
        assert_eq!(split_ext(".env.local"), ".local");
        assert_eq!(split_ext("noext"), "");
    }

    #[test]
    fn test_path_helpers() {
        assert_eq!(normal_win_path("C:/Users/Alice/"), "c:\\users\\alice");
        assert_eq!(normal_win_path("C:\\"), "c:\\");
        assert_eq!(
            split_win_parts("C:\\Users\\Alice\\Docs"),
            vec!["C:\\", "Users", "Alice", "Docs"]
        );
        assert_eq!(split_win_parts("C:\\"), vec!["C:\\"]);
    }

    #[test]
    fn test_unsafe_attrs_cloud_folder() {
        // Cloud placeholder directory hydrated locally -> safe
        assert!(!is_unsafe_attrs(0x410, 0x9000_001A));
        // Offline / recall -> unsafe
        assert!(is_unsafe_attrs(0x1410, 0x9000_001A));
        assert!(is_unsafe_attrs(0x40410, 0x9000_001A));
        // Standard symlink -> unsafe
        assert!(is_unsafe_attrs(0x410, 0xA000_000C));
    }

    #[test]
    fn test_filetime_conversion() {
        assert_eq!(filetime_to_ns(116_444_736_000_000_000), 0);
        assert_eq!(filetime_to_ns(0), 0);
        assert_eq!(filetime_to_ns(130_000_000_000_000_000), 1_355_526_400_000_000_000);
    }

    #[test]
    fn test_safe_filenames() {
        assert!(is_safe_filename("hello.txt", false));
        assert!(!is_safe_filename("bad.", false));
        assert!(!is_safe_filename("bad ", false));
        assert!(!is_safe_filename("CON.txt", false));
        assert!(!is_safe_filename("COM¹.dat", false));
        assert!(!is_safe_filename("a/b", false));
        assert!(!is_safe_filename("surrogate", true));
    }

    #[test]
    fn test_seal_and_bitflip_detection() {
        let dir = std::env::temp_dir().join("tarodisk_rust_seal_test");
        let _ = fs::create_dir_all(&dir);
        let src = dir.join("prev.sqlite");
        let dst = dir.join("copy.sqlite");
        {
            let mut f = fs::File::create(&src).unwrap();
            f.write_all(b"SQLite format 3\0test payload data 123456").unwrap();
        }
        seal_file(src.to_str().unwrap()).unwrap();
        assert!(verify_and_copy_sealed_db(src.to_str().unwrap(), dst.to_str().unwrap()).unwrap());
        assert!(dst.exists());
        let _ = fs::remove_file(&dst);

        // Flip 1 byte in src -> seal must detect and refuse copy
        let mut bytes = fs::read(&src).unwrap();
        bytes[10] ^= 0x01;
        fs::write(&src, &bytes).unwrap();
        assert!(!verify_and_copy_sealed_db(src.to_str().unwrap(), dst.to_str().unwrap()).unwrap());
        assert!(!dst.exists());

        // Restore valid bytes + re-seal, then test stray -wal, missing seal, and truncation
        bytes[10] ^= 0x01;
        fs::write(&src, &bytes).unwrap();
        seal_file(src.to_str().unwrap()).unwrap();
        let wal = dir.join("prev.sqlite-wal");
        fs::write(&wal, b"wal").unwrap();
        assert!(!verify_and_copy_sealed_db(src.to_str().unwrap(), dst.to_str().unwrap()).unwrap());
        let _ = fs::remove_file(&wal);
        fs::write(&src, &bytes[..10]).unwrap();
        assert!(!verify_and_copy_sealed_db(src.to_str().unwrap(), dst.to_str().unwrap()).unwrap());
        let _ = fs::remove_file(seal_path_for(src.to_str().unwrap()));
        assert!(!verify_and_copy_sealed_db(src.to_str().unwrap(), dst.to_str().unwrap()).unwrap());
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn test_mft_fixup_and_runlist_and_record_parse() {
        let dummy_strings: crate::config::EngineStrings = serde_json::from_str(
            r#"{
            "win_managed":"","link_dir":"","link_file":"","link_with_target_tpl":"",
            "link_no_target_tpl":"","link_cloud":"","err_need_dir":"","err_skip_parent_tpl":"",
            "err_skip_item_tpl":"","conflict_skipped":"","changed_since_scan":"","method_standard":"",
            "method_mft_opening":"","method_mft_fast":"","method_mft_admin":"","method_mft_ntfs_only":"",
            "method_mft_read_err_tpl":"","method_standard_reason_tpl":"","ntfs_local_only":"",
            "ntfs_non_ntfs_tpl":"","ntfs_need_31":"","ntfs_out_of_range":"","ntfs_bad_range":"",
            "ntfs_short_read":"","ntfs_bad_magic":"bad_magic","ntfs_bad_usa":"bad_usa",
            "ntfs_bad_stride":"bad_stride","ntfs_inconsistent":"inconsistent",
            "ntfs_bad_attr_bounds":"bad_bounds","ntfs_bad_attr_header":"bad_hdr",
            "ntfs_bad_attr_len":"bad_len","ntfs_no_attr_end":"no_end",
            "ntfs_bad_resident":"bad_res","ntfs_bad_data_form":"bad_form",
            "ntfs_bad_data_start":"bad_start","ntfs_bad_data_layout":"bad_layout",
            "ntfs_data_oob":"oob","ntfs_need_extents":"need_ext",
            "ntfs_no_data":"no_data","ntfs_no_seq":"no_seq","ntfs_bad_times":"bad_times",
            "ntfs_bad_name":"bad_name","ntfs_bad_size":"bad_size","ntfs_overlap":"overlap",
            "ntfs_missing_times":"missing_times","ntfs_unsafe_name":"unsafe_name",
            "ntfs_no_root":"no_root","ntfs_incomplete":"incomplete","ntfs_ext_mismatch":"ext_mm"
        }"#,
        )
        .unwrap();

        let mut raw = vec![0u8; 1024];
        raw[0..4].copy_from_slice(b"FILE");
        raw[4..6].copy_from_slice(&48u16.to_le_bytes());
        raw[6..8].copy_from_slice(&3u16.to_le_bytes());
        raw[16..18].copy_from_slice(&1u16.to_le_bytes());
        raw[20..22].copy_from_slice(&56u16.to_le_bytes());
        raw[22..24].copy_from_slice(&1u16.to_le_bytes());
        raw[24..28].copy_from_slice(&132u32.to_le_bytes());
        raw[48..50].copy_from_slice(&[7, 0]);
        raw[50..52].copy_from_slice(&[9, 0]);
        raw[52..54].copy_from_slice(&[11, 0]);
        raw[510..512].copy_from_slice(&[7, 0]);
        raw[1022..1024].copy_from_slice(&[7, 0]);
        raw[128..132].copy_from_slice(&0xFFFF_FFFFu32.to_le_bytes());

        // Non-resident 0x80 runlist: LCN=1, 34 clusters
        raw[56..60].copy_from_slice(&0x80u32.to_le_bytes());
        raw[60..64].copy_from_slice(&72u32.to_le_bytes());
        raw[64] = 1;
        raw[72..80].copy_from_slice(&0u64.to_le_bytes());
        raw[80..88].copy_from_slice(&33u64.to_le_bytes());
        raw[88..90].copy_from_slice(&64u16.to_le_bytes());
        raw[120..124].copy_from_slice(&[0x11, 34, 1, 0]);

        let fixed = fix_record(&raw, 512, &dummy_strings).unwrap();
        assert_eq!(&fixed[510..512], &[9, 0]);
        assert_eq!(&fixed[1022..1024], &[11, 0]);

        let runs = parse_mft_runs(&fixed, 100, 512, 17 * 1024, &dummy_strings).unwrap();
        assert_eq!(runs, vec![(512, 34 * 512)]);
        assert!(parse_raw_record(&vec![0u8; 1024], 512, 16, 0, &dummy_strings)
            .unwrap()
            .is_none());
    }

    #[test]
    fn test_dirs_bin_roundtrip_and_corruption() {
        let entries = vec![
            CachedDirEntry {
                reference: 5,
                parent_ref: 5,
                path: "C:\\".to_string(),
                parent_path: None,
                name: "C:\\".to_string(),
                flags_unsafe: false,
                mtime_ns: 1_700_000_000_000_000_000,
                direct_size: 0,
                direct_count: 0,
                excluded_or_managed: false,
            },
            CachedDirEntry {
                reference: 42,
                parent_ref: 5,
                path: "C:\\使用者\\測試".to_string(),
                parent_path: Some("C:\\".to_string()),
                name: "測試".to_string(),
                flags_unsafe: true,
                mtime_ns: -12345,
                direct_size: 4096,
                direct_count: 3,
                excluded_or_managed: true,
            },
        ];
        let encoded = encode_dirs_bin(&entries);
        let decoded = decode_dirs_bin(&encoded).unwrap();
        assert_eq!(decoded.len(), 2);
        assert_eq!(decoded[0].reference, 5);
        assert_eq!(decoded[0].parent_ref, 5);
        assert!(decoded[0].path.is_empty());
        assert_eq!(decoded[0].parent_path, None);
        assert_eq!(decoded[0].name, "C:\\");
        assert!(!decoded[0].flags_unsafe);
        assert_eq!(decoded[0].mtime_ns, 1_700_000_000_000_000_000);
        assert_eq!(decoded[1].reference, 42);
        assert_eq!(decoded[1].parent_ref, 5);
        assert!(decoded[1].path.is_empty());
        assert_eq!(decoded[1].parent_path, None);
        assert_eq!(decoded[1].name, "測試");
        assert!(decoded[1].flags_unsafe);
        assert_eq!(decoded[1].mtime_ns, -12345);
        assert_eq!(decoded[1].direct_size, 4096);
        assert_eq!(decoded[1].direct_count, 3);

        let mut bad_magic = encoded.clone();
        bad_magic[0] = b'X';
        assert!(decode_dirs_bin(&bad_magic).is_err());

        assert!(decode_dirs_bin(&encoded[..encoded.len() - 3]).is_err());

        let mut bad_flags = encoded.clone();
        bad_flags[9 + 16] = 2;
        assert!(decode_dirs_bin(&bad_flags).is_err());

        let mut trailing = encoded.clone();
        trailing.push(0);
        assert!(decode_dirs_bin(&trailing).is_err());
    }

    #[test]
    fn test_attribute_list_and_run_stitching() {
        let dummy_strings: crate::config::EngineStrings = serde_json::from_str(
            r#"{
            "win_managed":"","link_dir":"","link_file":"","link_with_target_tpl":"",
            "link_no_target_tpl":"","link_cloud":"","err_need_dir":"","err_skip_parent_tpl":"",
            "err_skip_item_tpl":"","conflict_skipped":"","changed_since_scan":"","method_standard":"",
            "method_mft_opening":"","method_mft_fast":"","method_mft_admin":"","method_mft_ntfs_only":"",
            "method_mft_read_err_tpl":"","method_standard_reason_tpl":"","ntfs_local_only":"",
            "ntfs_non_ntfs_tpl":"","ntfs_need_31":"","ntfs_out_of_range":"","ntfs_bad_range":"",
            "ntfs_short_read":"","ntfs_bad_magic":"bad_magic","ntfs_bad_usa":"bad_usa",
            "ntfs_bad_stride":"bad_stride","ntfs_inconsistent":"inconsistent",
            "ntfs_bad_attr_bounds":"bad_bounds","ntfs_bad_attr_header":"bad_hdr",
            "ntfs_bad_attr_len":"bad_len","ntfs_no_attr_end":"no_end",
            "ntfs_bad_resident":"bad_res","ntfs_bad_data_form":"bad_form",
            "ntfs_bad_data_start":"bad_start","ntfs_bad_data_layout":"bad_layout",
            "ntfs_data_oob":"oob","ntfs_need_extents":"need_ext",
            "ntfs_no_data":"no_data","ntfs_no_seq":"no_seq","ntfs_bad_times":"bad_times",
            "ntfs_bad_name":"bad_name","ntfs_bad_size":"bad_size","ntfs_overlap":"overlap",
            "ntfs_missing_times":"missing_times","ntfs_unsafe_name":"unsafe_name",
            "ntfs_no_root":"no_root","ntfs_incomplete":"incomplete","ntfs_ext_mismatch":"ext_mm"
        }"#,
        )
        .unwrap();

        let make_entry = |attr_type: u32, name_len: u8, rec_ref: u64| -> Vec<u8> {
            let mut e = vec![0u8; 32];
            e[0..4].copy_from_slice(&attr_type.to_le_bytes());
            e[4..6].copy_from_slice(&32u16.to_le_bytes());
            e[6] = name_len;
            e[7] = 26;
            e[16..24].copy_from_slice(&rec_ref.to_le_bytes());
            e
        };
        let mut attr_list = Vec::new();
        attr_list.extend_from_slice(&make_entry(0x30, 0, 10)); // ignored ($FILE_NAME)
        attr_list.extend_from_slice(&make_entry(0x80, 0, 0)); // base record 0 (skipped by helper)
        attr_list.extend_from_slice(&make_entry(0x80, 4, 99)); // named $DATA stream (ignored)
        attr_list.extend_from_slice(&make_entry(0x80, 0, 42 | (1u64 << 48))); // extension record 42

        let ext_refs = parse_attribute_list_data_records(&attr_list, &dummy_strings).unwrap();
        assert_eq!(ext_refs, vec![42]);

        let stitched = stitch_mft_run_segments(
            vec![
                (10, 19, vec![(81920, 40960)]),
                (0, 9, vec![(4096, 40960)]),
            ],
            4096,
            20 * 4096,
            &dummy_strings,
        )
        .unwrap();
        assert_eq!(stitched, vec![(4096, 40960), (81920, 40960)]);

        // Gap in VCNs rejected
        assert!(stitch_mft_run_segments(
            vec![(0, 9, vec![(4096, 40960)]), (11, 19, vec![(81920, 36864)])],
            4096,
            20 * 4096,
            &dummy_strings,
        )
        .is_err());

        // Short total length rejected
        assert!(stitch_mft_run_segments(
            vec![(0, 9, vec![(4096, 40960)])],
            4096,
            20 * 4096,
            &dummy_strings,
        )
        .is_err());
    }
}
