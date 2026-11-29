use std::collections::{HashMap, HashSet, VecDeque};
use std::fs;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;

use rusqlite::{params, Connection};
use serde_json::json;

use crate::classifier::{fast_to_lowercase, normal_win_path, split_ext, Classifier, FolderInfo};
use crate::config::{EngineStrings, ScanConfig};
use crate::db::{
    decode_dirs_bin, finalize_db_to_delete_mode, open_fast_build_db, read_verified_blob,
    seal_file, seal_path_for, verify_and_copy_sealed_db, write_mft_cache_blobs, AgeBlobEntry,
    CacheMetaBlob,
};
use crate::events::Emitter;
use crate::mft::{
    block_of_ref, is_safe_filename, open_volume_mft, read_and_parse_mft, read_mft_blocks_batch,
    coalesce_block_runs, max_blocks_per_read, MftError, ParsedRecord, VolumeMftHandle, RECORDS_PER_BLOCK, REF_MASK, ROOT_RECORD,
};
use crate::model::{
    age_sensitive_flag, is_unsafe_attrs, join_win, AgeSensitiveEntry, CachedDirEntry, FileRow,
    FolderNode, IssueRow, MftCacheData, StringPool, DAY_NS, MAX_ISSUES,
};
use crate::win_walk::{format_link_reason, live_check_reparse_or_recall};

/// Fall back to a full scan once more than this share of MFT blocks would need decoding.
const MAX_CHANGED_BLOCKS_PCT: usize = 15;
/// Cap on separate read requests for blocks pulled in by moved/renamed directories. Each is a seek
/// on a spinning disk; past this a sequential full scan is the faster path.
const MAX_EXTRA_READ_REQUESTS: usize = 2_000;
/// Caches written before `mft_read_end_ns` existed only know when the scan started; assume the MFT
/// read finished within this long after that.
const LEGACY_SNAPSHOT_MARGIN_NS: i64 = 10 * 60 * 1_000_000_000;

#[inline]
fn over_changed_limit(blocks: usize, total_blocks: usize) -> bool {
    blocks > total_blocks * MAX_CHANGED_BLOCKS_PCT / 100
}

pub struct IncrementalOutcome {
    pub files: i64,
    pub bytes: i64,
    pub skipped: i64,
    pub hit_blocks: usize,
    pub changed_blocks: usize,
}

#[inline]
fn trace_fallback(emitter: &Emitter, config: &ScanConfig, root: &str, reason: &str) {
    trace_fallback_detail(emitter, config, root, reason, None);
}

#[inline]
fn trace_fallback_detail(
    emitter: &Emitter,
    config: &ScanConfig,
    root: &str,
    reason: &str,
    detail: Option<&str>,
) {
    if config.trace {
        let mut payload = json!({
            "root": root,
            "reason": reason,
        });
        if let Some(d) = detail {
            payload["detail"] = json!(d);
        }
        emitter.emit("incremental_fallback", payload);
    }
}

fn cleanup_failed_dest(conn: Option<Connection>, dest_db: &str) {
    if let Some(c) = conn {
        drop(c);
    }
    let _ = fs::remove_file(dest_db);
    let _ = fs::remove_file(seal_path_for(dest_db));
    for sfx in ["-wal", "-shm", "-journal"] {
        let _ = fs::remove_file(format!("{}{}", dest_db, sfx));
    }
}

pub fn try_incremental_mft_scan(
    root: &str,
    classifier: &Classifier,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
    sorted_exclusions: &[String],
    config: &ScanConfig,
    cancel: &AtomicBool,
    emitter: &Emitter,
) -> Result<Option<IncrementalOutcome>, MftError> {
    let prev_db = match config.previous_db.as_deref() {
        Some(p) if !p.is_empty() && config.roots.len() == 1 => p,
        _ => return Ok(None),
    };

    if !verify_and_copy_sealed_db(prev_db, &config.destination).unwrap_or(false) {
        trace_fallback(emitter, config, root, "copy_or_seal");
        return Ok(None);
    }

    emitter.phase("incremental_verify");

    let mut conn = match open_fast_build_db(&config.destination, 131072) {
        Ok(c) => c,
        Err(_) => {
            cleanup_failed_dest(None, &config.destination);
            return Ok(None);
        }
    };

    let inner_res = try_incremental_inner(
        &mut conn,
        root,
        classifier,
        exclusions,
        excluded_names,
        sorted_exclusions,
        config,
        cancel,
        emitter,
    );
    match inner_res {
        Ok(Some(outcome)) => {
            emitter.phase("commit");
            if finalize_db_to_delete_mode(conn).is_err() {
                cleanup_failed_dest(None, &config.destination);
                return Ok(None);
            }
            emitter.phase("seal");
            if seal_file(&config.destination).is_err() {
                cleanup_failed_dest(None, &config.destination);
                return Ok(None);
            }
            Ok(Some(outcome))
        }
        Ok(None) => {
            cleanup_failed_dest(Some(conn), &config.destination);
            Ok(None)
        }
        Err(e) => {
            cleanup_failed_dest(Some(conn), &config.destination);
            Err(e)
        }
    }
}

fn try_incremental_inner(
    conn: &mut Connection,
    root: &str,
    classifier: &Classifier,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
    sorted_exclusions: &[String],
    config: &ScanConfig,
    cancel: &AtomicBool,
    emitter: &Emitter,
) -> Result<Option<IncrementalOutcome>, MftError> {
    let (
        meta,
        old_block_digests,
        cached_dirs,
        old_splits,
        old_conflicts,
        old_age_entries,
        old_skipped_by_block,
    ) = match load_and_verify_cache(conn, root, sorted_exclusions, config) {
        Some(data) => data,
        None => {
            trace_fallback(emitter, config, root, "cache_verify_or_meta_mismatch");
            return Ok(None);
        }
    };

    let vol = open_volume_mft(root, &config.strings)?;

    if vol.serial != meta.volume_serial
        || vol.sector != meta.sector_size
        || vol.record_size != meta.record_size
    {
        trace_fallback(emitter, config, root, "volume_geometry_mismatch");
        return Ok(None);
    }

    let mut forced_blocks: HashSet<u32> = HashSet::new();
    for b in old_conflicts.iter() {
        if *b >= 0 {
            forced_blocks.insert(*b as u32);
        }
    }
    let old_cut7 = meta.scan_now_ns - 7 * DAY_NS;
    let new_cut7 = config.now_ns - 7 * DAY_NS;
    let old_cut30 = meta.scan_now_ns - 30 * DAY_NS;
    let new_cut30 = config.now_ns - 30 * DAY_NS;
    for entry in &old_age_entries {
        if entry.block < 0 {
            continue;
        }
        let m = entry.mtime_ns;
        let flipped_tmp = entry.is_old_tmp && ((m <= old_cut7) != (m <= new_cut7));
        let prev_dl_old = entry.is_downloads && (m <= old_cut30);
        let new_dl_old = entry.is_downloads && (m <= new_cut30);
        let prev_days = (meta.scan_now_ns - m) / DAY_NS;
        let new_days = (config.now_ns - m) / DAY_NS;
        if flipped_tmp
            || (prev_dl_old != new_dl_old)
            || (new_dl_old && prev_days != new_days)
        {
            forced_blocks.insert(entry.block as u32);
        }
    }

    let mft_started = Instant::now();
    let parsed = read_and_parse_mft(
        root,
        &vol,
        Some(&old_block_digests),
        Some(&forced_blocks),
        cancel,
        emitter,
        &config.strings,
    )?;

    if config.trace {
        emitter.emit(
            "mft_cache",
            json!({
                "root": root,
                "hit_blocks": parsed.hits,
                "decoded_blocks": parsed.misses,
            }),
        );
        let elapsed = mft_started.elapsed().as_secs_f64();
        emitter.emit(
            "mft_attempt",
            json!({
                "root": root,
                "seconds": elapsed,
                "read_seconds": parsed.read_seconds,
                "read_bytes": parsed.read_bytes,
                "setup_parse_build_seconds": elapsed - parsed.read_seconds,
            }),
        );
    }

    let total_blocks = parsed.block_digests.len().max(1);
    if parsed.misses * 100 > total_blocks * MAX_CHANGED_BLOCKS_PCT {
        trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
        return Ok(None);
    }

    emitter.stage(root, &config.strings.method_mft_fast, true);

    // Zero changes fast path!
    if parsed.parsed_blocks.is_empty() && parsed.block_digests.len() == old_block_digests.len() {
        let verified_ok: Option<(i64, i64)> = (|| {
            let (db_cnt, db_bytes): (i64, i64) = conn
                .query_row(
                    "SELECT count(*), coalesce(sum(size), 0) FROM files_raw",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .ok()?;
            let (r_bytes, r_cnt): (i64, i64) = conn
                .query_row(
                    "SELECT size, count FROM folders_raw WHERE parent_id IS NULL",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .ok()?;
            if db_cnt == r_cnt && db_bytes == r_bytes {
                Some((db_cnt, db_bytes))
            } else {
                None
            }
        })();
        if let Some((cnt, bytes)) = verified_ok {
            let cache_data = MftCacheData {
                volume_serial: vol.serial,
                sector_size: vol.sector,
                record_size: vol.record_size,
                mft_start_lcn: vol.start_lcn,
                mft_length: vol.length as i64,
                block_digests: parsed.block_digests,
                mft_read_end_ns: parsed.read_end_ns,
                dir_entries: cached_dirs,
                split_refs: old_splits,
                conflict_blocks: old_conflicts,
                age_sensitive: old_age_entries
                    .into_iter()
                    .map(|a| AgeSensitiveEntry {
                        path: a.path,
                        block: a.block,
                        is_old_tmp: a.is_old_tmp,
                        is_downloads: a.is_downloads,
                        mtime_ns: a.mtime_ns,
                    })
                    .collect(),
                skipped_by_block: old_skipped_by_block,
            };
            let tx = match conn.unchecked_transaction() {
                Ok(t) => t,
                Err(_) => return Ok(None),
            };
            if write_mft_cache_blobs(
                &tx,
                &cache_data,
                config,
                sorted_exclusions,
                meta.total_skipped,
            )
            .is_err()
                || tx.commit().is_err()
            {
                return Ok(None);
            }
            return Ok(Some(IncrementalOutcome {
                files: cnt,
                bytes,
                skipped: meta.total_skipped,
                hit_blocks: parsed.hits,
                changed_blocks: 0,
            }));
        }
        return Ok(None);
    }

    let mut extra_fetch_seconds: f64 = 0.0;

    // Populate map of changed blocks (actually changed on disk or forced by conflicts/age)
    let mut parsed_by_block: HashMap<u32, Vec<ParsedRecord>> = parsed.parsed_blocks.into_iter().collect();
    let new_num_blocks = parsed.block_digests.len();
    let mut removed_blocks: Vec<i32> = Vec::new();
    for b in new_num_blocks..old_block_digests.len() {
        removed_blocks.push(b as i32);
    }

    let mut checked_ext_blocks: HashSet<u32> = parsed_by_block.keys().copied().collect();
    let mut old_bases_by_ext_blk: HashMap<i32, Vec<u32>> = HashMap::new();
    let mut old_ext_blks_by_base_ref: HashMap<u64, Vec<u32>> = HashMap::new();
    for &(base_ref, ext_blk) in &old_splits {
        let base_blk = block_of_ref(base_ref);
        if ext_blk >= 0 && base_blk != ext_blk as u32 {
            old_bases_by_ext_blk.entry(ext_blk).or_default().push(base_blk);
            if (ext_blk as usize) < new_num_blocks {
                old_ext_blks_by_base_ref
                    .entry(base_ref)
                    .or_default()
                    .push(ext_blk as u32);
            }
        }
    }

    // Depth-1 base lookup for changed/removed extension blocks (never cascades transitively)
    {
        let mut need_bases: HashSet<u32> = HashSet::new();
        for &b in parsed_by_block.keys() {
            if let Some(bases) = old_bases_by_ext_blk.get(&(b as i32)) {
                for &base_blk in bases {
                    if !parsed_by_block.contains_key(&base_blk) && (base_blk as usize) < new_num_blocks {
                        need_bases.insert(base_blk);
                    }
                }
            }
        }
        for &b in &removed_blocks {
            if let Some(bases) = old_bases_by_ext_blk.get(&b) {
                for &base_blk in bases {
                    if !parsed_by_block.contains_key(&base_blk) && (base_blk as usize) < new_num_blocks {
                        need_bases.insert(base_blk);
                    }
                }
            }
        }
        for recs in parsed_by_block.values() {
            for r in recs {
                if r.base_ref != 0 && (r.base_ref & REF_MASK) >= 16 {
                    let b = block_of_ref(r.base_ref);
                    if !parsed_by_block.contains_key(&b) && (b as usize) < new_num_blocks {
                        need_bases.insert(b);
                    }
                }
            }
        }
        if !need_bases.is_empty() {
            if over_changed_limit(parsed_by_block.len() + need_bases.len(), total_blocks) {
                trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
                return Ok(None);
            }
            let base_vec: Vec<u32> = need_bases.into_iter().collect();
            let _ = fetch_extra_blocks(
                &vol,
                new_num_blocks,
                &base_vec,
                &mut parsed_by_block,
                &mut extra_fetch_seconds,
                &config.strings,
            )?;
        }
    }

    // Read-only extension block cache (used to complete changed split base records without writing unchanged blocks)
    let mut readonly_ext_blocks: HashMap<u32, Vec<ParsedRecord>> = HashMap::new();
    if !sync_ro_extensions(
        &vol,
        new_num_blocks,
        total_blocks,
        &old_ext_blks_by_base_ref,
        &parsed_by_block,
        &mut readonly_ext_blocks,
        &mut extra_fetch_seconds,
        cancel,
        &config.strings,
    )? {
        trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
        return Ok(None);
    }

    // Assemble & merge split/extension records in changed blocks
    let mut merged = assemble_parsed_blocks(
        &parsed_by_block,
        &readonly_ext_blocks,
        &checked_ext_blocks,
        config,
    )?;

    // Check B: Directory topology change detection
    let mut root_ref: Option<u64> = None;
    let mut old_dirs_by_ref: HashMap<u64, CachedDirEntry> =
        HashMap::with_capacity(cached_dirs.len());
    for d in cached_dirs {
        if (d.reference & REF_MASK) == ROOT_RECORD {
            root_ref = Some(d.reference);
        }
        old_dirs_by_ref.insert(d.reference, d);
    }
    let root_ref = match merged.root_ref.or(root_ref) {
        Some(r) => r,
        None => return Ok(None),
    };
    resolve_dir_paths_in_place(
        &mut old_dirs_by_ref,
        root_ref,
        root,
        exclusions,
        excluded_names,
    );
    let mut old_children_by_parent: HashMap<u64, Vec<u64>> =
        HashMap::with_capacity(old_dirs_by_ref.len() / 2);
    for (&r, d) in &old_dirs_by_ref {
        if r != root_ref {
            old_children_by_parent
                .entry(d.parent_ref)
                .or_default()
                .push(r);
        }
    }

    let mut new_dirs_parsed: HashMap<u64, (u64, String, bool, i64, i32)> = HashMap::new();
    for rec in &merged.entries {
        if rec.directory && !rec.links.is_empty() {
            let (pref, ref name, _) = rec.links[0];
            let unsafe_flag = is_unsafe_attrs(rec.attrs, rec.tag);
            new_dirs_parsed.insert(
                rec.reference,
                (pref, name.clone(), unsafe_flag, rec.mtime, rec.block),
            );
        }
    }

    let mut affected_refs: HashSet<u64> = HashSet::new();
    let mut bfs: VecDeque<u64> = VecDeque::new();
    for (&r, old_d) in &old_dirs_by_ref {
        if r == root_ref {
            continue;
        }
        let blk = block_of_ref(r);
        if parsed_by_block.contains_key(&blk) {
            let changed_topo = match new_dirs_parsed.get(&r) {
                None => true,
                Some((pref, name, uns, _, _)) => {
                    *pref != old_d.parent_ref || name != &old_d.name || *uns != old_d.flags_unsafe
                }
            };
            if changed_topo && affected_refs.insert(r) {
                bfs.push_back(r);
            }
        }
    }
    while let Some(r) = bfs.pop_front() {
        if let Some(ch) = old_children_by_parent.get(&r) {
            for &c in ch {
                if affected_refs.insert(c) {
                    bfs.push_back(c);
                }
            }
        }
        if affected_refs.len() > 10_000 {
            trace_fallback(emitter, config, root, "affected_dirs_over_limit");
            return Ok(None);
        }
    }

    if !affected_refs.is_empty() {
        let mut extra_blocks: HashSet<u32> = HashSet::new();
        {
            let mut stmt = match conn.prepare_cached(
                "SELECT DISTINCT r.block FROM folders_raw d \
                 JOIN files_raw r ON r.folder_id = d.id \
                 WHERE (d.path = ?1 OR (d.path >= ?2 AND d.path < ?3)) AND r.block >= 0",
            ) {
                Ok(s) => s,
                Err(_) => return Ok(None),
            };
            for &r in &affected_refs {
                if let Some(d) = old_dirs_by_ref.get(&r) {
                    let prefix = if d.path.ends_with('\\') {
                        d.path.clone()
                    } else {
                        format!("{}\\", d.path)
                    };
                    let mut upper_chars: Vec<u16> = prefix.encode_utf16().collect();
                    if let Some(last) = upper_chars.last_mut() {
                        *last += 1;
                    }
                    let upper = String::from_utf16_lossy(&upper_chars);
                    if let Ok(rows) = stmt.query_map(params![&d.path, prefix, upper], |row| row.get::<_, i32>(0)) {
                        for b_res in rows {
                            if let Ok(b) = b_res {
                                if b >= 0 && !parsed_by_block.contains_key(&(b as u32)) {
                                    extra_blocks.insert(b as u32);
                                }
                            }
                        }
                    }
                }
            }
        }
        let mut extra_vec: Vec<u32> = extra_blocks.into_iter().collect();
        extra_vec.sort_unstable();
        let read_requests = coalesce_block_runs(
            &extra_vec,
            max_blocks_per_read((vol.record_size as u64) * (RECORDS_PER_BLOCK as u64)),
        )
        .len();
        if over_changed_limit(parsed_by_block.len() + extra_vec.len(), total_blocks)
            || extra_vec.len() * RECORDS_PER_BLOCK > 128_000
            || read_requests > MAX_EXTRA_READ_REQUESTS
        {
            trace_fallback(emitter, config, root, "affected_dirs_over_limit");
            return Ok(None);
        }
        let added = fetch_extra_blocks(
            &vol,
            new_num_blocks,
            &extra_vec,
            &mut parsed_by_block,
            &mut extra_fetch_seconds,
            &config.strings,
        )?;
        if !added.is_empty() {
            for b in added {
                checked_ext_blocks.insert(b);
            }
            if !sync_ro_extensions(
                &vol,
                new_num_blocks,
                total_blocks,
                &old_ext_blks_by_base_ref,
                &parsed_by_block,
                &mut readonly_ext_blocks,
                &mut extra_fetch_seconds,
                cancel,
                &config.strings,
            )? {
                trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
                return Ok(None);
            }
            merged = assemble_parsed_blocks(
                &parsed_by_block,
                &readonly_ext_blocks,
                &checked_ext_blocks,
                config,
            )?;
        }
    }

    // Build complete updated directory table in RAM before checking cross-block file conflicts
    let build_updated_dirs = |merged_entries: &[MergedParsedEntry],
                              parsed_map: &HashMap<u32, Vec<ParsedRecord>>|
     -> HashMap<u64, CachedDirEntry> {
        let mut updated: HashMap<u64, CachedDirEntry> =
            HashMap::with_capacity(old_dirs_by_ref.len() + 64);
        for (&r, d) in &old_dirs_by_ref {
            let blk = block_of_ref(r);
            if r == root_ref
                || (!parsed_map.contains_key(&blk) && !removed_blocks.contains(&(blk as i32)))
            {
                let mut cloned = d.clone();
                cloned.path.clear();
                cloned.parent_path = None;
                cloned.excluded_or_managed = false;
                updated.insert(r, cloned);
            }
        }
        // Insert/update newly parsed directories (excluding conflicts which omit all claimants)
        let mut dir_siblings: HashMap<(u64, String), Vec<u64>> = HashMap::new();
        let mut conflict_keys: HashSet<(u64, String)> = HashSet::new();
        for rec in merged_entries {
            if rec.directory && !rec.links.is_empty() {
                for (pref, name, _) in &rec.links {
                    let key = (*pref, name.clone());
                    let vec = dir_siblings.entry(key.clone()).or_default();
                    vec.push(rec.reference);
                    if vec.len() > 1 {
                        conflict_keys.insert(key);
                    }
                }
            }
        }
        for rec in merged_entries {
            if !rec.directory || rec.links.is_empty() {
                continue;
            }
            let (pref, ref name, _) = rec.links[0];
            if conflict_keys.contains(&(pref, name.clone())) {
                continue;
            }
            let prev_dir = old_dirs_by_ref.get(&rec.reference);
            updated.insert(
                rec.reference,
                CachedDirEntry {
                    reference: rec.reference,
                    parent_ref: pref,
                    path: String::new(),
                    parent_path: None,
                    name: name.clone(),
                    flags_unsafe: is_unsafe_attrs(rec.attrs, rec.tag),
                    mtime_ns: rec.mtime,
                    direct_size: prev_dir.map_or(0, |od| od.direct_size),
                    direct_count: prev_dir.map_or(0, |od| od.direct_count),
                    excluded_or_managed: false,
                },
            );
        }
        resolve_dir_paths_in_place(&mut updated, root_ref, root, exclusions, excluded_names);
        updated
    };

    let check_c_started = Instant::now();
    let mut updated_dirs = build_updated_dirs(&merged.entries, &parsed_by_block);

    // Check C: Cross-block name conflict check grouped by folder (O(touched_folders) instead of O(files))
    loop {
        let mut extra_conflict_blocks: HashSet<u32> = HashSet::new();
        {
            let mut names_by_parent: HashMap<u64, HashSet<&str>> = HashMap::new();
            for rec in &merged.entries {
                for (pref, name, _) in &rec.links {
                    names_by_parent.entry(*pref).or_default().insert(name.as_str());
                }
            }
            let mut dir_by_parent_name: HashMap<(u64, &str), u64> =
                HashMap::with_capacity(names_by_parent.len() * 2);
            for (&r, d) in &updated_dirs {
                if r != root_ref && names_by_parent.contains_key(&d.parent_ref) {
                    dir_by_parent_name.insert((d.parent_ref, d.name.as_str()), r);
                }
            }
            for rec in &merged.entries {
                for (pref, name, _) in &rec.links {
                    if let Some(&other_dir_ref) = dir_by_parent_name.get(&(*pref, name.as_str())) {
                        if other_dir_ref != rec.reference {
                            let ob = block_of_ref(other_dir_ref);
                            if !parsed_by_block.contains_key(&ob) {
                                extra_conflict_blocks.insert(ob);
                            }
                        }
                    }
                }
            }
            let mut stmt = match conn.prepare_cached(
                "SELECT r.name, r.block FROM folders_raw d \
                 JOIN files_raw r ON r.folder_id = d.id \
                 WHERE d.path = ?1 AND r.block >= 0",
            ) {
                Ok(s) => s,
                Err(_) => return Ok(None),
            };
            for (pref, names_set) in names_by_parent {
                if let Some(parent_dir) = updated_dirs.get(&pref) {
                    if parent_dir.flags_unsafe || parent_dir.excluded_or_managed {
                        continue;
                    }
                    if let Ok(rows) = stmt.query_map(params![&parent_dir.path], |r| {
                        Ok((r.get::<_, String>(0)?, r.get::<_, i32>(1)?))
                    }) {
                        for row in rows {
                            if let Ok((existing_name, existing_blk)) = row {
                                if !parsed_by_block.contains_key(&(existing_blk as u32))
                                    && names_set.contains(existing_name.as_str())
                                {
                                    extra_conflict_blocks.insert(existing_blk as u32);
                                }
                            }
                        }
                    }
                }
            }
        }
        if extra_conflict_blocks.is_empty() {
            break;
        }
        if over_changed_limit(parsed_by_block.len() + extra_conflict_blocks.len(), total_blocks) {
            trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
            return Ok(None);
        }
        let conflict_vec: Vec<u32> = extra_conflict_blocks.into_iter().collect();
        let added = fetch_extra_blocks(
            &vol,
            new_num_blocks,
            &conflict_vec,
            &mut parsed_by_block,
            &mut extra_fetch_seconds,
            &config.strings,
        )?;
        for b in added {
            checked_ext_blocks.insert(b);
        }
        // Pull any base blocks if new extensions arrived in checked blocks
        loop {
            let mut need: Vec<u32> = Vec::new();
            for &blk in &checked_ext_blocks {
                if let Some(recs) = parsed_by_block.get(&blk) {
                    for r in recs {
                        if r.base_ref != 0 && (r.base_ref & REF_MASK) >= 16 {
                            let b = block_of_ref(r.base_ref);
                            if !parsed_by_block.contains_key(&b) && (b as usize) < new_num_blocks {
                                need.push(b);
                            }
                        }
                    }
                }
            }
            if need.is_empty() {
                break;
            }
            let _ = fetch_extra_blocks(
                &vol,
                new_num_blocks,
                &need,
                &mut parsed_by_block,
                &mut extra_fetch_seconds,
                &config.strings,
            )?;
        }
        if !sync_ro_extensions(
            &vol,
            new_num_blocks,
            total_blocks,
            &old_ext_blks_by_base_ref,
            &parsed_by_block,
            &mut readonly_ext_blocks,
            &mut extra_fetch_seconds,
            cancel,
            &config.strings,
        )? {
            trace_fallback(emitter, config, root, "changed_blocks_over_15pct");
            return Ok(None);
        }
        merged = assemble_parsed_blocks(
            &parsed_by_block,
            &readonly_ext_blocks,
            &checked_ext_blocks,
            config,
        )?;
        updated_dirs = build_updated_dirs(&merged.entries, &parsed_by_block);
    }
    let check_c_seconds = check_c_started.elapsed().as_secs_f64();

    // A directory that becomes visible now (restored from $Recycle.Bin, moved out of an excluded or
    // Windows-managed tree, renamed away from an exclusion, or no longer a placeholder/reparse point)
    // may contain children whose MFT blocks did not change. Those children were never cached, so the
    // incremental path cannot see them: fall back to a full scan.
    {
        let mut dir_ctime: HashMap<u64, i64> = HashMap::new();
        for rec in &merged.entries {
            if rec.directory {
                dir_ctime.insert(rec.reference, rec.ctime);
            }
        }
        let snapshot_ns = if meta.mft_read_end_ns > 0 {
            meta.mft_read_end_ns
        } else {
            meta.scan_now_ns.saturating_add(LEGACY_SNAPSHOT_MARGIN_NS)
        };
        if has_newly_visible_moved_dir(
            &updated_dirs,
            &old_dirs_by_ref,
            &dir_ctime,
            root_ref,
            snapshot_ns,
            config.now_ns,
        ) {
            trace_fallback(emitter, config, root, "dir_became_visible");
            return Ok(None);
        }
    }
    let apply_started = Instant::now();

    // Final set of changed blocks
    let mut all_changed_blocks: HashSet<i32> = parsed_by_block.keys().map(|&b| b as i32).collect();
    for b in removed_blocks {
        all_changed_blocks.insert(b);
    }

    // Build FolderInfo cache lazily for directories referenced by changed entries
    let mut folder_info_cache: HashMap<String, FolderInfo> = HashMap::new();
    let mut new_files: Vec<(String, String, FileRow)> = Vec::new();
    let mut new_issues: Vec<IssueRow> = Vec::new();
    let mut new_age_entries: Vec<AgeSensitiveEntry> = old_age_entries
        .into_iter()
        .filter(|a| !all_changed_blocks.contains(&a.block))
        .map(|a| AgeSensitiveEntry {
            path: a.path,
            block: a.block,
            is_old_tmp: a.is_old_tmp,
            is_downloads: a.is_downloads,
            mtime_ns: a.mtime_ns,
        })
        .collect();
    let mut new_skipped_by_block: HashMap<i32, i64> = old_skipped_by_block
        .into_iter()
        .filter(|(b, _)| !all_changed_blocks.contains(b))
        .collect();
    for &b in &all_changed_blocks {
        new_skipped_by_block.insert(b, 0);
    }

    let mut new_split_refs: HashSet<(u64, i32)> = old_splits
        .into_iter()
        .filter(|&(base_ref, ext_blk)| {
            let base_blk = block_of_ref(base_ref) as i32;
            !all_changed_blocks.contains(&base_blk) && !all_changed_blocks.contains(&ext_blk)
        })
        .collect();
    for pair in merged.split_refs {
        new_split_refs.insert(pair);
    }
    let mut new_conflict_blocks: HashSet<i32> = old_conflicts
        .into_iter()
        .filter(|b| !all_changed_blocks.contains(b))
        .collect();

    let mut pool = StringPool::new();
    let mut inserted_direct_by_folder: HashMap<String, (i64, i64)> = HashMap::new();

    // Detect conflicts across merged entries cleanly
    let mut sibling_buckets: HashMap<(u64, String), Vec<(usize, i32)>> = HashMap::new();
    for (idx, rec) in merged.entries.iter().enumerate() {
        for (pref, name, _) in &rec.links {
            sibling_buckets
                .entry((*pref, name.clone()))
                .or_default()
                .push((idx, rec.block));
        }
    }

    let mut emitted_conflicts: HashSet<(u64, String)> = HashSet::new();

    for (idx, mut rec) in merged.entries.into_iter().enumerate() {
        let mut links = std::mem::take(&mut rec.links);
        for (pref, name, _) in links.drain(..) {
            let parent_dir = match updated_dirs.get(&pref) {
                Some(d) if !d.flags_unsafe && !d.excluded_or_managed => d,
                _ => continue,
            };
            let key = (pref, name.clone());
            let bucket = &sibling_buckets[&key];
            if bucket.len() > 1 {
                for &(_, b) in bucket {
                    new_conflict_blocks.insert(b);
                }
                if emitted_conflicts.insert(key) {
                    let child_path = join_win(&parent_dir.path, &name);
                    *new_skipped_by_block.entry(rec.block).or_insert(0) += 1;
                    new_issues.push(IssueRow {
                        path: child_path,
                        reason: config.strings.conflict_skipped.clone(),
                        block: rec.block,
                    });
                }
                continue;
            }

            let lower_name = name.to_lowercase();
            let child_path = join_win(&parent_dir.path, &name);
            if lower_name == "$recycle.bin" || lower_name == "system volume information" {
                *new_skipped_by_block.entry(rec.block).or_insert(0) += 1;
                new_issues.push(IssueRow {
                    path: child_path,
                    reason: config.strings.win_managed.clone(),
                    block: rec.block,
                });
                continue;
            }
            if excluded_names.contains(&lower_name)
                && exclusions.contains(&normal_win_path(&child_path))
            {
                continue;
            }

            let mut entry_attrs = rec.attrs;
            let mut entry_tag = rec.tag;
            let mut entry_is_dir = rec.directory;
            let mut entry_size = rec.size;
            let mut entry_mtime = rec.mtime;
            let mut entry_ctime = rec.ctime;

            if (entry_attrs & 0x40000) != 0 && (entry_attrs & (0x1000 | 0x400000)) == 0 {
                new_conflict_blocks.insert(rec.block);
                match live_check_reparse_or_recall(&child_path) {
                    Ok((lattrs, ltag, lis_dir, lsz, lmtime, lctime, lino)) => {
                        if lino != rec.reference {
                            *new_skipped_by_block.entry(rec.block).or_insert(0) += 1;
                            new_issues.push(IssueRow {
                                path: child_path,
                                reason: config.strings.changed_since_scan.clone(),
                                block: rec.block,
                            });
                            continue;
                        }
                        entry_attrs = lattrs;
                        entry_tag = ltag;
                        entry_is_dir = lis_dir;
                        entry_size = lsz;
                        entry_mtime = lmtime;
                        entry_ctime = lctime;
                    }
                    Err(e) => {
                        *new_skipped_by_block.entry(rec.block).or_insert(0) += 1;
                        new_issues.push(IssueRow {
                            path: child_path,
                            reason: e.to_string(),
                            block: rec.block,
                        });
                        continue;
                    }
                }
            }

            if is_unsafe_attrs(entry_attrs, entry_tag) {
                *new_skipped_by_block.entry(rec.block).or_insert(0) += 1;
                new_issues.push(IssueRow {
                    path: child_path.clone(),
                    reason: format_link_reason(
                        &child_path,
                        entry_attrs,
                        entry_is_dir,
                        &config.strings,
                    ),
                    block: rec.block,
                });
                continue;
            }

            if entry_is_dir {
                continue;
            }

            let info = folder_info_cache
                .entry(parent_dir.path.clone())
                .or_insert_with(|| classifier.folder_from_scratch(&parent_dir.path));
            let ext = split_ext(&lower_name);
            let (kind, what, advice, reason, _) = classifier.judge(
                &name,
                &lower_name,
                ext,
                entry_size,
                entry_mtime,
                info,
            );
            let (is_age, is_old_tmp, is_dl) = age_sensitive_flag(classifier, info, &lower_name, ext);
            if is_age {
                new_age_entries.push(AgeSensitiveEntry {
                    path: child_path.clone(),
                    block: rec.block,
                    is_old_tmp,
                    is_downloads: is_dl,
                    mtime_ns: entry_mtime,
                });
            }
            let what_id = pool.intern_str(what.as_ref());
            let reason_id = pool.intern_str(reason.as_ref());
            let e = inserted_direct_by_folder
                .entry(parent_dir.path.clone())
                .or_insert((0, 0));
            e.0 += entry_size;
            e.1 += 1;
            new_files.push((
                child_path,
                parent_dir.path.clone(),
                FileRow {
                    folder_idx: 0,
                    name: name.into_boxed_str(),
                    ext: ext.to_string().into_boxed_str(),
                    kind,
                    advice,
                    what_id,
                    reason_id,
                    size: entry_size,
                    mtime: entry_mtime,
                    ctime: entry_ctime,
                    block: rec.block,
                },
            ));
        }
        let _ = idx;
    }

    // Apply SQLite delta transaction with strict invariant verification
    let mut total_skipped: i64 = new_skipped_by_block.values().sum();
    let (final_count, final_bytes): (i64, i64) = {
        let tx = match conn.unchecked_transaction() {
            Ok(t) => t,
            Err(_) => return Ok(None),
        };

        let tx_res: Result<(i64, i64), String> = (|| {
            tx.execute_batch("CREATE TEMP TABLE IF NOT EXISTS changed_blk (b INTEGER PRIMARY KEY)")
                .map_err(|e| e.to_string())?;
            {
                let mut stmt_b = tx
                    .prepare("INSERT OR IGNORE INTO changed_blk(b) VALUES (?1)")
                    .map_err(|e| e.to_string())?;
                for &b in &all_changed_blocks {
                    stmt_b.execute(params![b]).map_err(|e| e.to_string())?;
                }
            }

            // Read old direct counts/sizes in changed_blocks per folder
            let mut deleted_by_folder: HashMap<String, (i64, i64)> = HashMap::new();
            {
                let mut stmt_q = tx
                    .prepare(
                        "SELECT d.path, count(*), coalesce(sum(r.size), 0) \
                         FROM files_raw r JOIN folders_raw d ON d.id = r.folder_id \
                         WHERE r.block IN (SELECT b FROM changed_blk) GROUP BY d.path",
                    )
                    .map_err(|e| e.to_string())?;
                let rows = stmt_q
                    .query_map([], |r| {
                        Ok((
                            r.get::<_, String>(0)?,
                            r.get::<_, i64>(1)?,
                            r.get::<_, i64>(2)?,
                        ))
                    })
                    .map_err(|e| e.to_string())?;
                for row in rows {
                    let (folder, cnt, sz) = row.map_err(|e| e.to_string())?;
                    deleted_by_folder.insert(folder, (sz, cnt));
                }
            }

            tx.execute(
                "DELETE FROM files_raw WHERE block IN (SELECT b FROM changed_blk)",
                [],
            )
            .map_err(|e| e.to_string())?;
            tx.execute(
                "DELETE FROM issues WHERE block IN (SELECT b FROM changed_blk)",
                [],
            )
            .map_err(|e| e.to_string())?;
            tx.execute_batch("DELETE FROM duplicates; DELETE FROM plan; DELETE FROM growth;")
                .map_err(|e| e.to_string())?;

            // Update direct totals on updated_dirs & exclude unsafe/system/excluded dirs from folders table
            for d in updated_dirs.values_mut() {
                if let Some(old_d) = old_dirs_by_ref.get(&d.reference) {
                    if let Some(&(dsz, dcnt)) = deleted_by_folder.get(&old_d.path) {
                        d.direct_size -= dsz;
                        d.direct_count -= dcnt;
                    }
                }
                if let Some(&(isz, icnt)) = inserted_direct_by_folder.get(&d.path) {
                    d.direct_size += isz;
                    d.direct_count += icnt;
                }
                if d.direct_size < 0 || d.direct_count < 0 {
                    return Err("negative direct folder total".to_string());
                }
            }

            // Build rolled-up FolderNodes for non-unsafe, non-excluded folders
            let mut updated_dirs = updated_dirs;
            updated_dirs.retain(|_, d| !emitted_conflicts.contains(&(d.parent_ref, d.name.clone())));
            let mut visible_dirs: Vec<FolderNode> = updated_dirs
                .values()
                .filter(|d| !d.flags_unsafe && !d.excluded_or_managed)
                .map(|d| FolderNode {
                    path: d.path.clone(),
                    parent: d.parent_path.clone(),
                    size: d.direct_size,
                    count: d.direct_count,
                    depth: 0,
                    is_downloads: false,
                })
                .collect();

            // Roll up bottom-up sorted by path length descending (children always longer than parents)
            let parent_idx: Vec<Option<usize>> = {
                let mut path_to_idx: HashMap<&str, usize> =
                    HashMap::with_capacity(visible_dirs.len());
                for (i, f) in visible_dirs.iter().enumerate() {
                    path_to_idx.insert(f.path.as_str(), i);
                }
                visible_dirs
                    .iter()
                    .map(|f| f.parent.as_deref().and_then(|p| path_to_idx.get(p).copied()))
                    .collect()
            };
            let mut order: Vec<usize> = (0..visible_dirs.len()).collect();
            order.sort_unstable_by(|&a, &b| visible_dirs[b].path.len().cmp(&visible_dirs[a].path.len()));
            for idx in order {
                if let Some(pidx) = parent_idx[idx] {
                    let (sz, cnt) = (visible_dirs[idx].size, visible_dirs[idx].count);
                    visible_dirs[pidx].size += sz;
                    visible_dirs[pidx].count += cnt;
                }
            }

            // Differential stable-ID sync on folders_raw
            let mut existing_folders: HashMap<String, (i64, Option<i64>, i64, i64)> =
                HashMap::with_capacity(visible_dirs.len());
            let mut max_folder_id: i64 = -1;
            {
                let mut stmt_ef = tx
                    .prepare("SELECT id, path, parent_id, size, count FROM folders_raw")
                    .map_err(|e| e.to_string())?;
                let rows = stmt_ef
                    .query_map([], |r| {
                        Ok((
                            r.get::<_, i64>(0)?,
                            r.get::<_, String>(1)?,
                            r.get::<_, Option<i64>>(2)?,
                            r.get::<_, i64>(3)?,
                            r.get::<_, i64>(4)?,
                        ))
                    })
                    .map_err(|e| e.to_string())?;
                for row in rows {
                    let (id, path, pid, sz, cnt) = row.map_err(|e| e.to_string())?;
                    if id > max_folder_id {
                        max_folder_id = id;
                    }
                    existing_folders.insert(path, (id, pid, sz, cnt));
                }
            }
            let mut folder_ids: HashMap<&str, i64> = HashMap::with_capacity(visible_dirs.len());
            for dir in &visible_dirs {
                let id = match existing_folders.get(&dir.path) {
                    Some(&(eid, _, _, _)) => eid,
                    None => {
                        max_folder_id += 1;
                        max_folder_id
                    }
                };
                folder_ids.insert(dir.path.as_str(), id);
            }
            {
                let mut stmt_chk = tx
                    .prepare("SELECT 1 FROM files_raw WHERE folder_id = ?1 LIMIT 1")
                    .map_err(|e| e.to_string())?;
                let mut stmt_del_f = tx
                    .prepare("DELETE FROM folders_raw WHERE id = ?1")
                    .map_err(|e| e.to_string())?;
                for (old_path, &(old_id, _, _, _)) in &existing_folders {
                    if !folder_ids.contains_key(old_path.as_str()) {
                        if stmt_chk.exists(params![old_id]).map_err(|e| e.to_string())? {
                            return Err("dangling folder_id".to_string());
                        }
                        stmt_del_f.execute(params![old_id]).map_err(|e| e.to_string())?;
                    }
                }
            }
            {
                let mut stmt_ins_d = tx
                    .prepare("INSERT INTO folders_raw(id, path, parent_id, size, count) VALUES (?1,?2,?3,?4,?5)")
                    .map_err(|e| e.to_string())?;
                let mut stmt_upd_d = tx
                    .prepare("UPDATE folders_raw SET parent_id=?1, size=?2, count=?3 WHERE id=?4")
                    .map_err(|e| e.to_string())?;
                for dir in &visible_dirs {
                    let fid = folder_ids[dir.path.as_str()];
                    let new_pid = dir
                        .parent
                        .as_deref()
                        .and_then(|p| folder_ids.get(p).copied());
                    match existing_folders.get(&dir.path) {
                        None => {
                            stmt_ins_d
                                .execute(params![fid, &dir.path, new_pid, dir.size, dir.count])
                                .map_err(|e| e.to_string())?;
                        }
                        Some(&(_, old_pid, old_sz, old_cnt))
                            if old_pid != new_pid || old_sz != dir.size || old_cnt != dir.count =>
                        {
                            stmt_upd_d
                                .execute(params![new_pid, dir.size, dir.count, fid])
                                .map_err(|e| e.to_string())?;
                        }
                        Some(_) => {}
                    }
                }
            }

            // Stable-ID sync on strings table
            let mut existing_strings: HashMap<String, i64> = HashMap::with_capacity(256);
            let mut max_str_id: i64 = -1;
            {
                let mut stmt_es = tx
                    .prepare("SELECT id, val FROM strings")
                    .map_err(|e| e.to_string())?;
                let rows = stmt_es
                    .query_map([], |r| Ok((r.get::<_, i64>(0)?, r.get::<_, String>(1)?)))
                    .map_err(|e| e.to_string())?;
                for row in rows {
                    let (id, val) = row.map_err(|e| e.to_string())?;
                    if id > max_str_id {
                        max_str_id = id;
                    }
                    existing_strings.insert(val, id);
                }
            }
            let mut pool_to_db_str: Vec<i64> = Vec::with_capacity(pool.as_slice().len());
            {
                let mut stmt_ins_s = tx
                    .prepare("INSERT INTO strings(id, val) VALUES (?1,?2)")
                    .map_err(|e| e.to_string())?;
                for s in pool.as_slice() {
                    let sid = if let Some(&id) = existing_strings.get(s) {
                        id
                    } else {
                        max_str_id += 1;
                        stmt_ins_s
                            .execute(params![max_str_id, s])
                            .map_err(|e| e.to_string())?;
                        existing_strings.insert(s.clone(), max_str_id);
                        max_str_id
                    };
                    pool_to_db_str.push(sid);
                }
            }

            {
                let mut stmt_ins = tx
                    .prepare(
                        "INSERT INTO files_raw(folder_id, name, ext, kind, what_id, advice, reason_id, size, mtime, ctime, block) \
                         VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
                    )
                    .map_err(|e| e.to_string())?;
                for (_full_path, folder_path, f) in &new_files {
                    let fid = *folder_ids
                        .get(folder_path.as_str())
                        .ok_or_else(|| "missing folder_id".to_string())?;
                    stmt_ins
                        .execute(params![
                            fid,
                            &*f.name,
                            &*f.ext,
                            f.kind,
                            pool_to_db_str[f.what_id as usize],
                            f.advice.as_str(),
                            pool_to_db_str[f.reason_id as usize],
                            f.size,
                            f.mtime,
                            f.ctime,
                            f.block,
                        ])
                        .map_err(|e| e.to_string())?;
                }
            }
            if !new_issues.is_empty() {
                let existing_issues: i64 = tx
                    .query_row("SELECT count(*) FROM issues", [], |r| r.get(0))
                    .map_err(|e| e.to_string())?;
                let room = (MAX_ISSUES as i64 - existing_issues).max(0) as usize;
                let mut stmt_iss = tx
                    .prepare("INSERT INTO issues(path, reason, block) VALUES (?1,?2,?3)")
                    .map_err(|e| e.to_string())?;
                for iss in new_issues.iter().take(room) {
                    stmt_iss
                        .execute(params![&iss.path, &iss.reason, iss.block])
                        .map_err(|e| e.to_string())?;
                }
            }

            let mut split_vec: Vec<(u64, i32)> = new_split_refs.into_iter().collect();
            split_vec.sort_unstable();
            let mut conflict_vec: Vec<i32> = new_conflict_blocks.into_iter().collect();
            conflict_vec.sort_unstable();
            let mut skipped_vec: Vec<(i32, i64)> = new_skipped_by_block
                .into_iter()
                .filter(|(_, c)| *c > 0)
                .collect();
            skipped_vec.sort_unstable_by_key(|p| p.0);
            total_skipped = skipped_vec.iter().map(|p| p.1).sum();

            let new_cache = MftCacheData {
                volume_serial: vol.serial,
                sector_size: vol.sector,
                record_size: vol.record_size,
                mft_start_lcn: vol.start_lcn,
                mft_length: vol.length as i64,
                block_digests: parsed.block_digests,
                mft_read_end_ns: parsed.read_end_ns,
                dir_entries: sorted_dirs(updated_dirs),
                split_refs: split_vec,
                conflict_blocks: conflict_vec,
                age_sensitive: new_age_entries,
                skipped_by_block: skipped_vec,
            };
            write_mft_cache_blobs(&tx, &new_cache, config, sorted_exclusions, total_skipped)?;

            // STRICT PRE-COMMIT INVARIANT CHECK
            let (db_cnt, db_bytes): (i64, i64) = tx
                .query_row(
                    "SELECT count(*), coalesce(sum(size), 0) FROM files_raw",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .map_err(|e| e.to_string())?;
            let (r_sz, r_cnt): (i64, i64) = tx
                .query_row(
                    "SELECT size, count FROM folders_raw WHERE parent_id IS NULL",
                    [],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )
                .map_err(|e| e.to_string())?;
            let neg_folders: i64 = tx
                .query_row(
                    "SELECT count(*) FROM folders_raw WHERE size < 0 OR count < 0",
                    [],
                    |r| r.get(0),
                )
                .map_err(|e| e.to_string())?;
            if db_cnt != r_cnt || db_bytes != r_sz || neg_folders != 0 {
                return Err(format!(
                    "invariant check failed: db=({},{}) root=({},{}) neg={}",
                    db_cnt, db_bytes, r_cnt, r_sz, neg_folders
                ));
            }
            Ok((db_cnt, db_bytes))
        })();

        match tx_res {
            Ok((cnt, bytes)) => {
                if tx.commit().is_err() {
                    return Ok(None);
                }
                (cnt, bytes)
            }
            Err(err) => {
                let _ = tx.rollback();
                trace_fallback_detail(emitter, config, root, "invariant_failed", Some(&err));
                return Ok(None);
            }
        }
    };

    if config.trace {
        emitter.emit(
            "incremental_timing",
            json!({
                "root": root,
                "extra_fetch_seconds": extra_fetch_seconds,
                "check_c_seconds": check_c_seconds,
                "apply_seconds": apply_started.elapsed().as_secs_f64(),
                "changed_blocks_final": all_changed_blocks.len(),
                "readonly_ext_blocks": readonly_ext_blocks.len(),
                "new_files_count": new_files.len(),
            }),
        );
    }

    Ok(Some(IncrementalOutcome {
        files: final_count,
        bytes: final_bytes,
        skipped: total_skipped,
        hit_blocks: parsed.hits,
        changed_blocks: parsed.misses,
    }))
}

fn load_and_verify_cache(
    conn: &Connection,
    root: &str,
    sorted_exclusions: &[String],
    config: &ScanConfig,
) -> Option<(
    CacheMetaBlob,
    Vec<[u8; 16]>,
    Vec<CachedDirEntry>,
    Vec<(u64, i32)>,
    Vec<i32>,
    Vec<AgeBlobEntry>,
    Vec<(i32, i64)>,
)> {
    let user_ver: i32 = conn
        .query_row("PRAGMA user_version", [], |r| r.get(0))
        .ok()?;
    if user_ver != config.schema_version {
        return None;
    }
    let meta_bytes = read_verified_blob(conn, "meta").ok()?;
    let meta: CacheMetaBlob = serde_json::from_slice(&meta_bytes).ok()?;
    if meta.version != 5
        || meta.schema_version != config.schema_version
        || meta.rules_version != config.rules_version
        || meta.locale != config.locale
        || meta.config_hash != config.config_hash
        || meta.root != root
        || meta.exclusions != sorted_exclusions
    {
        return None;
    }
    let blocks_raw = read_verified_blob(conn, "blocks").ok()?;
    if blocks_raw.len() % 16 != 0 {
        return None;
    }
    let mut digests = Vec::with_capacity(blocks_raw.len() / 16);
    for chunk in blocks_raw.chunks_exact(16) {
        digests.push(chunk.try_into().ok()?);
    }
    let dirs_raw = read_verified_blob(conn, "dirs").ok()?;
    let dirs: Vec<CachedDirEntry> = decode_dirs_bin(&dirs_raw).ok()?;
    let splits_raw = read_verified_blob(conn, "splits").ok()?;
    let splits: Vec<(u64, i32)> = serde_json::from_slice(&splits_raw).ok()?;
    let conflicts_raw = read_verified_blob(conn, "conflicts").ok()?;
    let conflicts: Vec<i32> = serde_json::from_slice(&conflicts_raw).ok()?;
    let age_raw = read_verified_blob(conn, "age_sensitive").ok()?;
    let age_entries: Vec<AgeBlobEntry> = serde_json::from_slice(&age_raw).ok()?;
    let skipped_raw = read_verified_blob(conn, "skipped_by_block").ok()?;
    let skipped_by_block: Vec<(i32, i64)> = serde_json::from_slice(&skipped_raw).ok()?;
    Some((
        meta,
        digests,
        dirs,
        splits,
        conflicts,
        age_entries,
        skipped_by_block,
    ))
}

struct MergedParsedEntry {
    reference: u64,
    block: i32,
    directory: bool,
    links: Vec<(u64, String, bool)>,
    size: i64,
    mtime: i64,
    ctime: i64,
    attrs: u32,
    tag: u32,
}

struct AssembledBatch {
    root_ref: Option<u64>,
    entries: Vec<MergedParsedEntry>,
    split_refs: Vec<(u64, i32)>,
}

fn assemble_parsed_blocks(
    parsed_by_block: &HashMap<u32, Vec<ParsedRecord>>,
    readonly_ext_blocks: &HashMap<u32, Vec<ParsedRecord>>,
    checked_ext_blocks: &HashSet<u32>,
    config: &ScanConfig,
) -> Result<AssembledBatch, MftError> {
    let mut split: HashMap<u64, ParsedRecord> = HashMap::new();
    let mut extensions: HashMap<u64, Vec<ParsedRecord>> = HashMap::new();
    let mut split_refs: HashSet<(u64, i32)> = HashSet::new();
    let mut root_ref: Option<u64> = None;
    let mut entries: Vec<MergedParsedEntry> = Vec::new();

    let push_final = |rec: ParsedRecord, out: &mut Vec<MergedParsedEntry>| -> Result<(), MftError> {
        if rec.names.is_empty() {
            return Ok(());
        }
        let mut links: Vec<(u64, String, bool)> = Vec::new();
        if rec.names.len() == 1 {
            let n = &rec.names[0];
            links.push((n.parent_ref, n.name.clone(), n.invalid_utf16));
        } else {
            let has_non_dos = rec.names.iter().any(|n| n.ns != 2);
            let mut seen: HashSet<(u64, &str)> = HashSet::new();
            for n in &rec.names {
                if has_non_dos && n.ns == 2 {
                    continue;
                }
                if seen.insert((n.parent_ref, n.name.as_str())) {
                    links.push((n.parent_ref, n.name.clone(), n.invalid_utf16));
                }
            }
        }
        let (created, modified, mut attrs) = match rec.times {
            Some(t) => t,
            None => return Err(MftError::Unsupported(config.strings.ntfs_missing_times.clone())),
        };
        if rec.directory && links.len() != 1 {
            return Err(MftError::Unsupported(config.strings.ntfs_missing_times.clone()));
        }
        if rec.reparse {
            attrs |= 0x400;
        }
        if rec.has_ea && (attrs & 0x400) == 0 {
            attrs &= !0x40000;
        }
        let mut valid_links = Vec::with_capacity(links.len());
        for (pref, name, inv_utf16) in links {
            let p_idx = pref & REF_MASK;
            if p_idx < 16 && p_idx != ROOT_RECORD {
                continue;
            }
            if !is_safe_filename(&name, inv_utf16) {
                return Err(MftError::Unsupported(config.strings.ntfs_unsafe_name.clone()));
            }
            valid_links.push((pref, name, inv_utf16));
        }
        if !valid_links.is_empty() {
            out.push(MergedParsedEntry {
                reference: rec.reference,
                block: rec.block,
                directory: rec.directory,
                links: valid_links,
                size: rec.size.unwrap_or(0),
                mtime: modified,
                ctime: created,
                attrs,
                tag: rec.tag,
            });
        }
        Ok(())
    };

    for recs in parsed_by_block.values() {
        for rec in recs.iter().cloned() {
            if (rec.reference & REF_MASK) == ROOT_RECORD {
                if !rec.directory || rec.base_ref != 0 {
                    return Err(MftError::Unsupported(config.strings.ntfs_no_root.clone()));
                }
                root_ref = Some(rec.reference);
            } else if rec.base_ref != 0 {
                if (rec.base_ref & REF_MASK) >= 16 {
                    extensions.entry(rec.base_ref).or_default().push(rec);
                }
            } else if rec.split {
                split.insert(rec.reference, rec);
            } else {
                push_final(rec, &mut entries)?;
            }
        }
    }

    // Attach matching extension records loaded read-only from unchanged partner blocks
    for (&ro_blk, recs) in readonly_ext_blocks {
        if parsed_by_block.contains_key(&ro_blk) {
            continue;
        }
        for rec in recs {
            if rec.base_ref != 0 && split.contains_key(&rec.base_ref) {
                extensions.entry(rec.base_ref).or_default().push(rec.clone());
            }
        }
    }

    for (ref_id, mut rec) in split {
        if let Some(extras) = extensions.remove(&ref_id) {
            for extra in extras {
                if extra.block != rec.block {
                    split_refs.insert((ref_id, extra.block));
                }
                rec.names.extend(extra.names);
                if rec.size.is_none() {
                    rec.size = extra.size;
                }
                if rec.times.is_none() {
                    rec.times = extra.times;
                }
                rec.has_ea |= extra.has_ea;
                rec.reparse |= extra.reparse;
                if rec.tag == 0 {
                    rec.tag = extra.tag;
                }
            }
        }
        push_final(rec, &mut entries)?;
    }

    // Only fail on orphaned extensions that came from checked (changed/conflict) blocks,
    // ignoring unrelated extensions riding inside pulled-in unchanged base blocks.
    let has_checked_mismatch = extensions.values().flatten().any(|ext| {
        ext.block >= 0 && checked_ext_blocks.contains(&(ext.block as u32))
    });
    if has_checked_mismatch {
        return Err(MftError::Unsupported(config.strings.ntfs_ext_mismatch.clone()));
    }

    Ok(AssembledBatch {
        root_ref,
        entries,
        split_refs: split_refs.into_iter().collect(),
    })
}

fn fetch_extra_blocks(
    vol: &VolumeMftHandle,
    new_num_blocks: usize,
    blks: &[u32],
    map: &mut HashMap<u32, Vec<ParsedRecord>>,
    fetch_secs: &mut f64,
    strings: &EngineStrings,
) -> Result<Vec<u32>, MftError> {
    let mut to_fetch: Vec<u32> = blks
        .iter()
        .copied()
        .filter(|b| !map.contains_key(b) && (*b as usize) < new_num_blocks)
        .collect();
    if to_fetch.is_empty() {
        return Ok(Vec::new());
    }
    to_fetch.sort_unstable();
    to_fetch.dedup();
    let t0 = Instant::now();
    let fetched = read_mft_blocks_batch(vol, &to_fetch, strings)?;
    *fetch_secs += t0.elapsed().as_secs_f64();
    let mut added = Vec::with_capacity(fetched.len());
    for (b, recs) in fetched {
        map.insert(b, recs);
        added.push(b);
    }
    Ok(added)
}

#[allow(clippy::too_many_arguments)]
fn sync_ro_extensions(
    vol: &VolumeMftHandle,
    new_num_blocks: usize,
    total_blocks: usize,
    old_ext_blks_by_base_ref: &HashMap<u64, Vec<u32>>,
    parsed_map: &HashMap<u32, Vec<ParsedRecord>>,
    ro_map: &mut HashMap<u32, Vec<ParsedRecord>>,
    fetch_secs: &mut f64,
    cancel: &AtomicBool,
    strings: &EngineStrings,
) -> Result<bool, MftError> {
    let mut need_ro: Vec<u32> = Vec::new();
    let mut queued: HashSet<u32> = HashSet::new();
    for (&blk, recs) in parsed_map {
        ro_map.remove(&blk);
        for r in recs {
            if r.split && r.base_ref == 0 {
                if let Some(ext_blks) = old_ext_blks_by_base_ref.get(&r.reference) {
                    for &eb in ext_blks {
                        if !parsed_map.contains_key(&eb)
                            && !ro_map.contains_key(&eb)
                            && (eb as usize) < new_num_blocks
                            && queued.insert(eb)
                        {
                            need_ro.push(eb);
                        }
                    }
                }
            }
        }
    }
    if over_changed_limit(ro_map.len() + need_ro.len(), total_blocks) {
        return Ok(false);
    }
    if cancel.load(Ordering::Relaxed) {
        return Err(MftError::Cancelled);
    }
    let _ = fetch_extra_blocks(vol, new_num_blocks, &need_ro, ro_map, fetch_secs, strings)?;
    Ok(true)
}

/// Directories in the cache are written grouped by parent so sibling names sit together: this keeps
/// the zlib-compressed `dirs` blob small and makes the output deterministic across runs.
fn sorted_dirs(dirs: HashMap<u64, CachedDirEntry>) -> Vec<CachedDirEntry> {
    let mut out: Vec<CachedDirEntry> = dirs.into_values().collect();
    out.sort_unstable_by_key(|d| (d.parent_ref, d.reference));
    out
}

/// True when some directory is visible in `updated` but its contents may be missing from the cache:
/// it was cached as hidden (unsafe, excluded or Windows-managed), or it was not cached at all and was
/// not created after the previous MFT snapshot (so it was moved in from a hidden tree).
fn has_newly_visible_moved_dir(
    updated: &HashMap<u64, CachedDirEntry>,
    old: &HashMap<u64, CachedDirEntry>,
    dir_ctime: &HashMap<u64, i64>,
    root_ref: u64,
    snapshot_ns: i64,
    now_ns: i64,
) -> bool {
    let visible = |d: &CachedDirEntry| !d.flags_unsafe && !d.excluded_or_managed;
    updated.iter().any(|(&r, d)| {
        if r == root_ref || !visible(d) {
            return false;
        }
        match old.get(&r) {
            Some(od) => !visible(od),
            None => match dir_ctime.get(&r) {
                // Created after the snapshot: every child record is newer too, so it lies in a changed block.
                Some(&ct) => ct <= snapshot_ns || ct > now_ns,
                None => true,
            },
        }
    })
}

fn resolve_dir_paths_in_place(
    dirs: &mut HashMap<u64, CachedDirEntry>,
    root_ref: u64,
    root_path: &str,
    exclusions: &HashSet<String>,
    excluded_names: &HashSet<String>,
) {
    let mut children: HashMap<u64, Vec<u64>> = HashMap::with_capacity(dirs.len() / 2);
    for (&r, d) in dirs.iter_mut() {
        d.path.clear();
        d.parent_path = None;
        d.excluded_or_managed = false;
        if r != root_ref {
            children.entry(d.parent_ref).or_default().push(r);
        }
    }
    if let Some(root_dir) = dirs.get_mut(&root_ref) {
        root_dir.path = root_path.to_string();
    } else {
        return;
    }
    let mut stack: Vec<(u64, String)> = vec![(root_ref, root_path.to_string())];
    while let Some((r, p_path)) = stack.pop() {
        if let Some(ch) = children.get(&r) {
            for &c in ch {
                let push_child: Option<String> = if let Some(cd) = dirs.get_mut(&c) {
                    if !cd.path.is_empty() {
                        None
                    } else {
                        let c_path = join_win(&p_path, &cd.name);
                        let is_win_managed = cd.name.eq_ignore_ascii_case("$recycle.bin")
                            || cd.name.eq_ignore_ascii_case("system volume information");
                        let is_excl = !is_win_managed
                            && !excluded_names.is_empty()
                            && excluded_names.contains(&fast_to_lowercase(&cd.name))
                            && exclusions.contains(&normal_win_path(&c_path));
                        cd.excluded_or_managed = is_win_managed || is_excl;
                        cd.path = c_path.clone();
                        cd.parent_path = Some(p_path.clone());
                        if cd.flags_unsafe || cd.excluded_or_managed {
                            None
                        } else {
                            Some(c_path)
                        }
                    }
                } else {
                    None
                };
                if let Some(c_path) = push_child {
                    stack.push((c, c_path));
                }
            }
        }
    }
    dirs.retain(|_, d| !d.path.is_empty());
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::ScanConfig;
    use crate::mft::ParsedName;

    fn dummy_config() -> ScanConfig {
        let mut cfg = ScanConfig::default();
        cfg.strings.ntfs_missing_times = "missing".to_string();
        cfg.strings.ntfs_unsafe_name = "unsafe".to_string();
        cfg.strings.ntfs_no_root = "no_root".to_string();
        cfg.strings.ntfs_incomplete = "incomplete".to_string();
        cfg.strings.ntfs_ext_mismatch = "ext_mm".to_string();
        cfg
    }

    #[test]
    fn test_incremental_readonly_ext_merge_without_cascade() {
        let cfg = dummy_config();
        let base_ref = (RECORDS_PER_BLOCK as u64) + 5; // block 1
        let unrelated_base_ref = (390 * RECORDS_PER_BLOCK) as u64; // unchanged block 390 (never loaded)

        let base_rec = ParsedRecord {
            reference: base_ref,
            block: 1,
            directory: false,
            base_ref: 0,
            split: true,
            names: vec![ParsedName {
                parent_ref: ROOT_RECORD,
                ns: 1,
                name: "split.bin".to_string(),
                invalid_utf16: false,
            }],
            size: Some(4096),
            times: None, // stored in extension block 50
            reparse: false,
            tag: 0,
            has_ea: false,
        };
        // Simulate an unrelated extension riding inside pulled-in block 1 whose base in block 390 is untouched
        let unrelated_ext = ParsedRecord {
            reference: (RECORDS_PER_BLOCK as u64) + 6,
            block: 1,
            directory: false,
            base_ref: unrelated_base_ref,
            split: false,
            names: vec![],
            size: Some(999),
            times: None,
            reparse: false,
            tag: 0,
            has_ea: false,
        };
        let mut parsed_by_block = HashMap::new();
        parsed_by_block.insert(1u32, vec![base_rec, unrelated_ext]);

        let ext_rec = ParsedRecord {
            reference: (50 * RECORDS_PER_BLOCK + 7) as u64,
            block: 50,
            directory: false,
            base_ref,
            split: false,
            names: vec![],
            size: None,
            times: Some((100, 200, 0x20)),
            reparse: false,
            tag: 0,
            has_ea: false,
        };
        let mut ro_ext = HashMap::new();
        ro_ext.insert(50u32, vec![ext_rec]);

        // Block 1 was NOT in actually_changed (pulled as base); checked_ext_blocks has e.g. block 200
        let checked = HashSet::from([200u32]);
        let batch = assemble_parsed_blocks(&parsed_by_block, &ro_ext, &checked, &cfg).unwrap();
        assert_eq!(batch.entries.len(), 1);
        assert_eq!(batch.entries[0].reference, base_ref);
        assert_eq!(batch.entries[0].size, 4096);
        assert_eq!(batch.entries[0].mtime, 200);
        assert_eq!(batch.split_refs, vec![(base_ref, 50)]);
    }

    #[test]
    fn test_resolve_dirs_preserves_root_and_stops_at_unsafe_or_excluded() {
        let mut dirs = HashMap::new();
        let dir = |reference: u64, parent_ref: u64, name: &str, flags_unsafe: bool| CachedDirEntry {
            reference,
            parent_ref,
            path: String::new(),
            parent_path: None,
            name: name.to_string(),
            flags_unsafe,
            mtime_ns: 0,
            direct_size: 0,
            direct_count: 0,
            excluded_or_managed: false,
        };
        dirs.insert(5, dir(5, 5, "C:\\", false));
        dirs.insert(10, dir(10, 5, "Normal", false));
        dirs.insert(11, dir(11, 10, "Child", false));
        dirs.insert(20, dir(20, 5, "SymLink", true));
        dirs.insert(21, dir(21, 20, "InsideLink", false));
        dirs.insert(30, dir(30, 5, "Secret", false));
        dirs.insert(31, dir(31, 30, "InsideSecret", false));
        dirs.insert(40, dir(40, 5, "$Recycle.Bin", false));
        dirs.insert(41, dir(41, 40, "S-1-5-21", false));

        let exclusions = HashSet::from(["c:\\secret".to_string()]);
        let excluded_names = HashSet::from(["secret".to_string()]);
        resolve_dir_paths_in_place(&mut dirs, 5, "C:\\", &exclusions, &excluded_names);

        assert_eq!(dirs[&5].path, "C:\\");
        assert_eq!(dirs[&5].parent_path, None);
        assert!(!dirs[&5].excluded_or_managed);
        assert_eq!(dirs[&11].path, "C:\\Normal\\Child");
        assert_eq!(dirs[&11].parent_path.as_deref(), Some("C:\\Normal"));
        assert!(!dirs[&11].excluded_or_managed);
        // Stopped at unsafe/excluded/recycle dirs: direct node present with flags set, descendants absent
        assert!(dirs.contains_key(&20));
        assert!(dirs[&20].flags_unsafe);
        assert!(!dirs[&20].excluded_or_managed);
        assert!(!dirs.contains_key(&21));
        assert!(dirs.contains_key(&30));
        assert!(dirs[&30].excluded_or_managed);
        assert!(!dirs.contains_key(&31));
        assert!(dirs.contains_key(&40));
        assert!(dirs[&40].excluded_or_managed);
        assert!(!dirs.contains_key(&41));
    }

    fn vis_dir(reference: u64, parent_ref: u64, name: &str) -> CachedDirEntry {
        CachedDirEntry {
            reference,
            parent_ref,
            path: format!("C:\\{}", name),
            parent_path: Some("C:\\".to_string()),
            name: name.to_string(),
            flags_unsafe: false,
            mtime_ns: 0,
            direct_size: 0,
            direct_count: 0,
            excluded_or_managed: false,
        }
    }

    #[test]
    fn test_newly_visible_dir_detection() {
        let snapshot = 1_000;
        let now = 5_000;
        let mut old = HashMap::new();
        old.insert(5, vis_dir(5, 5, ""));
        old.insert(10, vis_dir(10, 5, "Kept"));
        let mut hidden = vis_dir(20, 5, "OneDriveFolder");
        hidden.flags_unsafe = true;
        old.insert(20, hidden);

        let base = |extra: Option<CachedDirEntry>| {
            let mut u = HashMap::new();
            u.insert(5, vis_dir(5, 5, ""));
            u.insert(10, vis_dir(10, 5, "Kept"));
            if let Some(d) = extra {
                u.insert(d.reference, d);
            }
            u
        };
        let none: HashMap<u64, i64> = HashMap::new();

        // Nothing new: no fallback.
        assert!(!has_newly_visible_moved_dir(&base(None), &old, &none, 5, snapshot, now));
        // Placeholder became a real folder: always fall back, whatever its ctime.
        let ct = HashMap::from([(20u64, 4_000i64)]);
        assert!(has_newly_visible_moved_dir(&base(Some(vis_dir(20, 5, "OneDriveFolder"))), &old, &ct, 5, snapshot, now));
        // Still hidden: no fallback.
        let mut still = vis_dir(20, 5, "OneDriveFolder");
        still.flags_unsafe = true;
        assert!(!has_newly_visible_moved_dir(&base(Some(still)), &old, &ct, 5, snapshot, now));
        // Brand-new folder created after the snapshot: incremental is safe.
        let ct = HashMap::from([(30u64, 2_000i64)]);
        assert!(!has_newly_visible_moved_dir(&base(Some(vis_dir(30, 5, "New"))), &old, &ct, 5, snapshot, now));
        // Old folder moved in (restored from the Recycle Bin): fall back.
        let ct = HashMap::from([(30u64, 500i64)]);
        assert!(has_newly_visible_moved_dir(&base(Some(vis_dir(30, 5, "Restored"))), &old, &ct, 5, snapshot, now));
        // Created exactly at the snapshot, in the future, or with no ctime: fall back.
        for ct in [HashMap::from([(30u64, snapshot)]), HashMap::from([(30u64, now + 1)]), HashMap::new()] {
            assert!(has_newly_visible_moved_dir(&base(Some(vis_dir(30, 5, "X"))), &old, &ct, 5, snapshot, now));
        }
        // New folder created inside a hidden tree stays hidden: no fallback.
        let mut in_bin = vis_dir(31, 40, "$R123");
        in_bin.excluded_or_managed = true;
        let ct = HashMap::from([(31u64, 500i64)]);
        assert!(!has_newly_visible_moved_dir(&base(Some(in_bin)), &old, &ct, 5, snapshot, now));
    }

    #[test]
    fn test_sorted_dirs_is_deterministic_and_grouped_by_parent() {
        let mut m = HashMap::new();
        for (r, p) in [(9u64, 5u64), (7, 6), (5, 5), (6, 5), (8, 6)] {
            m.insert(r, vis_dir(r, p, "n"));
        }
        let order: Vec<(u64, u64)> = sorted_dirs(m).iter().map(|d| (d.parent_ref, d.reference)).collect();
        assert_eq!(order, vec![(5, 5), (5, 6), (5, 9), (6, 7), (6, 8)]);
    }

    #[test]
    fn test_coalesce_block_runs() {
        assert_eq!(coalesce_block_runs(&[], 8), vec![]);
        assert_eq!(coalesce_block_runs(&[3], 8), vec![(3, 1)]);
        assert_eq!(coalesce_block_runs(&[1, 2, 3, 7, 8, 20], 8), vec![(1, 3), (7, 2), (20, 1)]);
        assert_eq!(coalesce_block_runs(&[0, 1, 2, 3, 4], 2), vec![(0, 2), (2, 2), (4, 1)]);
        assert_eq!(coalesce_block_runs(&[u32::MAX - 1, u32::MAX], 8), vec![(u32::MAX - 1, 2)]);
        assert_eq!(max_blocks_per_read(32 * 1024), 128);
        assert_eq!(max_blocks_per_read(u64::MAX), 1);
    }
}
