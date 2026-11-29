use std::collections::HashMap;
use std::fs::{self, File};
use std::io::{BufReader, BufWriter, Read, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Instant;

use flate2::read::DeflateDecoder;
use flate2::write::DeflateEncoder;
use flate2::Compression;
use rusqlite::{params, Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::config::{PreviewStats, ScanConfig};
use crate::events::Emitter;
use crate::model::{CachedDirEntry, MftCacheData, ScanResult};

pub const TABLES_SQL: &str = r"
CREATE TABLE strings (id INTEGER PRIMARY KEY, val TEXT UNIQUE NOT NULL);
CREATE TABLE folders_raw (id INTEGER PRIMARY KEY, path TEXT NOT NULL, parent_id INTEGER, size INTEGER NOT NULL, count INTEGER NOT NULL);
CREATE TABLE files_raw (
    id INTEGER PRIMARY KEY, folder_id INTEGER NOT NULL, name TEXT NOT NULL, ext TEXT NOT NULL,
    kind TEXT NOT NULL, what_id INTEGER NOT NULL, advice TEXT NOT NULL, reason_id INTEGER NOT NULL,
    size INTEGER NOT NULL, mtime INTEGER NOT NULL, ctime INTEGER NOT NULL,
    block INTEGER NOT NULL DEFAULT -1
);
CREATE TABLE issues (id INTEGER PRIMARY KEY, path TEXT, reason TEXT, block INTEGER NOT NULL DEFAULT -1);
CREATE TABLE duplicates (id INTEGER PRIMARY KEY, digest TEXT, reclaim INTEGER, links INTEGER);
CREATE TABLE growth (id INTEGER PRIMARY KEY, previous INTEGER, delta INTEGER, change TEXT);
CREATE TABLE plan (rank INTEGER PRIMARY KEY, id INTEGER UNIQUE, estimate INTEGER, action TEXT, keep TEXT);
CREATE TABLE scan_cache (key TEXT PRIMARY KEY, digest BLOB NOT NULL, data BLOB NOT NULL);
CREATE VIEW folders AS
SELECT f.path, p.path AS parent, f.size, f.count
FROM folders_raw f LEFT JOIN folders_raw p ON p.id = f.parent_id;
CREATE VIEW files AS
SELECT r.id,
       CASE WHEN substr(d.path, -1) IN ('\', '/') THEN d.path || r.name ELSE d.path || '\' || r.name END AS path,
       d.path AS folder,
       r.name, r.ext, r.kind,
       sw.val AS what,
       r.advice,
       sr.val AS reason,
       r.size, r.mtime, r.ctime
FROM files_raw r
LEFT JOIN folders_raw d ON d.id = r.folder_id
LEFT JOIN strings sw ON sw.id = r.what_id
LEFT JOIN strings sr ON sr.id = r.reason_id;
";

pub const PREVIEW_TABLES_SQL: &str = r"
CREATE TABLE strings (id INTEGER PRIMARY KEY, val TEXT UNIQUE NOT NULL);
CREATE TABLE folders_raw (id INTEGER PRIMARY KEY, path TEXT NOT NULL, parent_id INTEGER, size INTEGER NOT NULL, count INTEGER NOT NULL);
CREATE TABLE files_raw (
    id INTEGER PRIMARY KEY, folder_id INTEGER NOT NULL, name TEXT NOT NULL, ext TEXT NOT NULL,
    kind TEXT NOT NULL, what_id INTEGER NOT NULL, advice TEXT NOT NULL, reason_id INTEGER NOT NULL,
    size INTEGER NOT NULL, mtime INTEGER NOT NULL, ctime INTEGER NOT NULL
);
CREATE TABLE issues (id INTEGER PRIMARY KEY, path TEXT, reason TEXT);
CREATE TABLE duplicates (id INTEGER PRIMARY KEY, digest TEXT, reclaim INTEGER, links INTEGER);
CREATE TABLE growth (id INTEGER PRIMARY KEY, previous INTEGER, delta INTEGER, change TEXT);
CREATE TABLE plan (rank INTEGER PRIMARY KEY, id INTEGER UNIQUE, estimate INTEGER, action TEXT, keep TEXT);
CREATE VIEW folders AS
SELECT f.path, p.path AS parent, f.size, f.count
FROM folders_raw f LEFT JOIN folders_raw p ON p.id = f.parent_id;
CREATE VIEW files AS
SELECT r.id,
       CASE WHEN substr(d.path, -1) IN ('\', '/') THEN d.path || r.name ELSE d.path || '\' || r.name END AS path,
       d.path AS folder,
       r.name, r.ext, r.kind,
       sw.val AS what,
       r.advice,
       sr.val AS reason,
       r.size, r.mtime, r.ctime
FROM files_raw r
LEFT JOIN folders_raw d ON d.id = r.folder_id
LEFT JOIN strings sw ON sw.id = r.what_id
LEFT JOIN strings sr ON sr.id = r.reason_id;
";

pub const PREVIEW_INDEXES_SQL: &[&str] = &[
    "CREATE UNIQUE INDEX IF NOT EXISTS folders_path ON folders_raw(path)",
    "CREATE INDEX IF NOT EXISTS folders_parent ON folders_raw(parent_id, size DESC)",
    "CREATE INDEX IF NOT EXISTS files_folder ON files_raw(folder_id)",
    "CREATE INDEX IF NOT EXISTS files_size ON files_raw(size DESC)",
    "CREATE INDEX IF NOT EXISTS files_advice ON files_raw(advice)",
    "CREATE INDEX IF NOT EXISTS duplicates_digest ON duplicates(digest)",
];

pub const FULL_INDEXES_SQL: &[&str] = &[
    "CREATE UNIQUE INDEX IF NOT EXISTS folders_path ON folders_raw(path)",
    "CREATE INDEX IF NOT EXISTS folders_parent ON folders_raw(parent_id, size DESC)",
    "CREATE INDEX IF NOT EXISTS files_folder ON files_raw(folder_id)",
    "CREATE INDEX IF NOT EXISTS files_size ON files_raw(size DESC)",
    "CREATE INDEX IF NOT EXISTS files_advice ON files_raw(advice)",
    "CREATE INDEX IF NOT EXISTS files_block ON files_raw(block) WHERE block >= 0",
    "CREATE INDEX IF NOT EXISTS duplicates_digest ON duplicates(digest)",
];

#[derive(Debug, Serialize, Deserialize)]
pub struct SealFile {
    pub version: u32,
    pub blake3: String,
    pub bytes: u64,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct CacheMetaBlob {
    pub version: u32,
    pub schema_version: i32,
    pub rules_version: u32,
    pub locale: String,
    pub config_hash: String,
    pub root: String,
    pub exclusions: Vec<String>,
    pub scan_now_ns: i64,
    pub volume_serial: u64,
    pub sector_size: u32,
    pub record_size: u32,
    pub mft_start_lcn: i64,
    pub mft_length: i64,
    pub total_skipped: i64,
    /// Unix ns when the MFT snapshot behind this cache was read. 0 in caches written before this field existed.
    #[serde(default)]
    pub mft_read_end_ns: i64,
}

#[derive(Debug, Serialize, Deserialize)]
pub struct AgeBlobEntry {
    pub path: String,
    pub block: i32,
    pub is_old_tmp: bool,
    pub is_downloads: bool,
    pub mtime_ns: i64,
}

pub fn seal_path_for(db_path: &str) -> String {
    format!("{}.seal", db_path)
}

pub fn open_fast_build_db(path: &str, cache_kib: i64) -> rusqlite::Result<Connection> {
    let is_new = !Path::new(path).exists() || fs::metadata(path).map_or(true, |m| m.len() == 0);
    let conn = Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_WRITE
            | OpenFlags::SQLITE_OPEN_CREATE
            | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )?;
    let page_sql = if is_new { "PRAGMA page_size=8192;\n" } else { "" };
    conn.execute_batch(&format!(
        "{}PRAGMA trusted_schema=OFF;
         PRAGMA journal_mode=OFF;
         PRAGMA synchronous=OFF;
         PRAGMA temp_store=MEMORY;
         PRAGMA mmap_size=268435456;
         PRAGMA cache_size=-{};
         PRAGMA locking_mode=EXCLUSIVE;",
        page_sql, cache_kib
    ))?;
    Ok(conn)
}

pub fn finalize_db_to_delete_mode(conn: Connection) -> rusqlite::Result<()> {
    conn.execute_batch(
        "PRAGMA locking_mode=NORMAL;
         PRAGMA journal_mode=DELETE;",
    )?;
    drop(conn);
    Ok(())
}

pub fn write_preview_db(
    preview_path: &str,
    result: &ScanResult,
    schema_version: i32,
    now_ns: i64,
) -> Result<PreviewStats, String> {
    let conn = open_fast_build_db(preview_path, 32768).map_err(|e| e.to_string())?;
    conn.execute_batch(PREVIEW_TABLES_SQL)
        .map_err(|e| e.to_string())?;
    conn.execute(&format!("PRAGMA user_version = {}", schema_version), [])
        .map_err(|e| e.to_string())?;

    let (stats, preview_indices) = result.compute_stats_and_preview_indices(now_ns);
    let mut path_to_idx: HashMap<&str, usize> = HashMap::with_capacity(result.folders.len().min(65536));
    for (i, dir) in result.folders.iter().enumerate() {
        path_to_idx.insert(dir.path.as_str(), i);
    }
    let mut needed = vec![false; result.folders.len()];
    for (i, dir) in result.folders.iter().enumerate() {
        if dir.depth <= 4 || dir.size >= 1_048_576 {
            needed[i] = true;
        }
    }
    for &idx in &preview_indices {
        let mut cur = Some(result.files[idx].folder_idx as usize);
        while let Some(fi) = cur {
            if needed[fi] {
                break;
            }
            needed[fi] = true;
            cur = result.folders[fi]
                .parent
                .as_deref()
                .and_then(|p| path_to_idx.get(p).copied());
        }
    }
    // Also ensure every kept dir's parent chain is present so folders VIEW never breaks
    for i in 0..result.folders.len() {
        if !needed[i] {
            continue;
        }
        let mut cur = result.folders[i]
            .parent
            .as_deref()
            .and_then(|p| path_to_idx.get(p).copied());
        while let Some(pi) = cur {
            if needed[pi] {
                break;
            }
            needed[pi] = true;
            cur = result.folders[pi]
                .parent
                .as_deref()
                .and_then(|p| path_to_idx.get(p).copied());
        }
    }

    {
        let tx = conn.unchecked_transaction().map_err(|e| e.to_string())?;
        {
            let mut stmt_s = tx
                .prepare("INSERT INTO strings(id, val) VALUES (?1,?2)")
                .map_err(|e| e.to_string())?;
            for (i, s) in result.pool.as_slice().iter().enumerate() {
                stmt_s
                    .execute(params![i as i64, s])
                    .map_err(|e| e.to_string())?;
            }
        }
        {
            let mut stmt_d = tx
                .prepare("INSERT INTO folders_raw(id, path, parent_id, size, count) VALUES (?1,?2,?3,?4,?5)")
                .map_err(|e| e.to_string())?;
            for (i, dir) in result.folders.iter().enumerate() {
                if needed[i] {
                    let parent_id = dir
                        .parent
                        .as_deref()
                        .and_then(|p| path_to_idx.get(p).copied())
                        .filter(|&pid| needed[pid])
                        .map(|pid| pid as i64);
                    stmt_d
                        .execute(params![i as i64, &dir.path, parent_id, dir.size, dir.count])
                        .map_err(|e| e.to_string())?;
                }
            }
        }
        {
            let mut stmt_f = tx
                .prepare(
                    "INSERT INTO files_raw(folder_id, name, ext, kind, what_id, advice, reason_id, size, mtime, ctime) \
                     VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
                )
                .map_err(|e| e.to_string())?;
            for idx in preview_indices {
                let f = &result.files[idx];
                stmt_f
                    .execute(params![
                        f.folder_idx as i64,
                        &*f.name,
                        &*f.ext,
                        f.kind,
                        f.what_id as i64,
                        f.advice.as_str(),
                        f.reason_id as i64,
                        f.size,
                        f.mtime,
                        f.ctime,
                    ])
                    .map_err(|e| e.to_string())?;
            }
        }
        {
            let mut stmt_i = tx
                .prepare("INSERT INTO issues(path, reason) VALUES (?1,?2)")
                .map_err(|e| e.to_string())?;
            for iss in &result.issues {
                stmt_i
                    .execute(params![&iss.path, &iss.reason])
                    .map_err(|e| e.to_string())?;
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
    }
    for sql in PREVIEW_INDEXES_SQL {
        conn.execute_batch(sql).map_err(|e| e.to_string())?;
    }
    finalize_db_to_delete_mode(conn).map_err(|e| e.to_string())?;
    Ok(stats)
}

pub fn write_full_db(
    dest_path: &str,
    result: &ScanResult,
    config: &ScanConfig,
    single_root_sorted_exclusions: &[String],
    cancel: &AtomicBool,
    emitter: &Emitter,
) -> Result<(), String> {
    let conn = open_fast_build_db(dest_path, 262144).map_err(|e| e.to_string())?;
    conn.execute_batch(TABLES_SQL).map_err(|e| e.to_string())?;
    conn.execute(
        &format!("PRAGMA user_version = {}", config.schema_version),
        [],
    )
    .map_err(|e| e.to_string())?;

    let mut path_to_idx: HashMap<&str, i64> = HashMap::with_capacity(result.folders.len());
    for (i, dir) in result.folders.iter().enumerate() {
        path_to_idx.insert(dir.path.as_str(), i as i64);
    }

    {
        let tx = conn.unchecked_transaction().map_err(|e| e.to_string())?;
        {
            let mut stmt_s = tx
                .prepare("INSERT INTO strings(id, val) VALUES (?1,?2)")
                .map_err(|e| e.to_string())?;
            for (i, s) in result.pool.as_slice().iter().enumerate() {
                stmt_s
                    .execute(params![i as i64, s])
                    .map_err(|e| e.to_string())?;
            }
        }
        {
            let mut stmt_d = tx
                .prepare("INSERT INTO folders_raw(id, path, parent_id, size, count) VALUES (?1,?2,?3,?4,?5)")
                .map_err(|e| e.to_string())?;
            for (i, dir) in result.folders.iter().enumerate() {
                if (i & 16383) == 0 && cancel.load(Ordering::Relaxed) {
                    return Err("cancelled".to_string());
                }
                let parent_id = dir
                    .parent
                    .as_deref()
                    .and_then(|p| path_to_idx.get(p).copied());
                stmt_d
                    .execute(params![i as i64, &dir.path, parent_id, dir.size, dir.count])
                    .map_err(|e| e.to_string())?;
            }
        }
        {
            let mut stmt = tx
                .prepare(
                    "INSERT INTO files_raw(folder_id, name, ext, kind, what_id, advice, reason_id, size, mtime, ctime, block) \
                     VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10,?11)",
                )
                .map_err(|e| e.to_string())?;
            for (i, f) in result.files.iter().enumerate() {
                if (i & 16383) == 0 && cancel.load(Ordering::Relaxed) {
                    return Err("cancelled".to_string());
                }
                stmt.execute(params![
                    f.folder_idx as i64,
                    &*f.name,
                    &*f.ext,
                    f.kind,
                    f.what_id as i64,
                    f.advice.as_str(),
                    f.reason_id as i64,
                    f.size,
                    f.mtime,
                    f.ctime,
                    f.block,
                ])
                .map_err(|e| e.to_string())?;
            }
        }
        {
            let mut stmt_i = tx
                .prepare("INSERT INTO issues(path, reason, block) VALUES (?1,?2,?3)")
                .map_err(|e| e.to_string())?;
            for iss in &result.issues {
                stmt_i
                    .execute(params![&iss.path, &iss.reason, iss.block])
                    .map_err(|e| e.to_string())?;
            }
        }
        if let Some(ref cache) = result.mft_cache {
            if config.roots.len() == 1 {
                write_mft_cache_blobs(
                    &tx,
                    cache,
                    config,
                    single_root_sorted_exclusions,
                    result.total_skipped,
                )?;
            }
        }
        tx.commit().map_err(|e| e.to_string())?;
    }

    if cancel.load(Ordering::Relaxed) {
        return Err("cancelled".to_string());
    }

    emitter.phase("indexes");
    let idx_started = Instant::now();
    for sql in FULL_INDEXES_SQL {
        if cancel.load(Ordering::Relaxed) {
            return Err("cancelled".to_string());
        }
        conn.execute_batch(sql).map_err(|e| e.to_string())?;
    }
    if config.trace {
        emitter.emit(
            "sqlite_indexes",
            json!({ "seconds": idx_started.elapsed().as_secs_f64() }),
        );
    }

    emitter.phase("commit");
    let commit_started = Instant::now();
    finalize_db_to_delete_mode(conn).map_err(|e| e.to_string())?;
    if config.trace {
        emitter.emit(
            "commit",
            json!({ "seconds": commit_started.elapsed().as_secs_f64() }),
        );
    }

    if result.mft_cache.is_some() && config.roots.len() == 1 {
        emitter.phase("seal");
        seal_file(dest_path)?;
    }

    Ok(())
}

pub fn encode_dirs_bin(dirs: &[CachedDirEntry]) -> Vec<u8> {
    let approx_bytes = 9 + dirs.len() * 64;
    let mut buf = Vec::with_capacity(approx_bytes);
    buf.extend_from_slice(b"TDDR2");
    buf.extend_from_slice(&(dirs.len() as u32).to_le_bytes());
    for d in dirs {
        buf.extend_from_slice(&d.reference.to_le_bytes());
        buf.extend_from_slice(&d.parent_ref.to_le_bytes());
        buf.push(u8::from(d.flags_unsafe));
        buf.extend_from_slice(&d.mtime_ns.to_le_bytes());
        buf.extend_from_slice(&d.direct_size.to_le_bytes());
        buf.extend_from_slice(&d.direct_count.to_le_bytes());
        let nb = d.name.as_bytes();
        buf.extend_from_slice(&(nb.len() as u32).to_le_bytes());
        buf.extend_from_slice(nb);
    }
    buf
}

pub fn decode_dirs_bin(bytes: &[u8]) -> Result<Vec<CachedDirEntry>, String> {
    const MAX_STR_LEN: usize = 1_048_576;
    if bytes.len() < 9 || &bytes[0..5] != b"TDDR2" {
        return Err("invalid TDDR2 header".to_string());
    }
    let count = u32::from_le_bytes(bytes[5..9].try_into().unwrap()) as usize;
    let mut cur = 9usize;

    let read_u8 = |c: &mut usize| -> Result<u8, String> {
        let v = *bytes.get(*c).ok_or_else(|| "unexpected EOF".to_string())?;
        *c += 1;
        Ok(v)
    };
    let read_u32 = |c: &mut usize| -> Result<u32, String> {
        let slice = bytes
            .get(*c..*c + 4)
            .ok_or_else(|| "unexpected EOF".to_string())?;
        *c += 4;
        Ok(u32::from_le_bytes(slice.try_into().unwrap()))
    };
    let read_u64 = |c: &mut usize| -> Result<u64, String> {
        let slice = bytes
            .get(*c..*c + 8)
            .ok_or_else(|| "unexpected EOF".to_string())?;
        *c += 8;
        Ok(u64::from_le_bytes(slice.try_into().unwrap()))
    };
    let read_i64 = |c: &mut usize| -> Result<i64, String> {
        let slice = bytes
            .get(*c..*c + 8)
            .ok_or_else(|| "unexpected EOF".to_string())?;
        *c += 8;
        Ok(i64::from_le_bytes(slice.try_into().unwrap()))
    };
    let read_str = |c: &mut usize| -> Result<String, String> {
        let len = read_u32(c)? as usize;
        if len > MAX_STR_LEN {
            return Err("string too long in TDDR2".to_string());
        }
        let slice = bytes
            .get(*c..*c + len)
            .ok_or_else(|| "unexpected EOF".to_string())?;
        *c += len;
        let s = std::str::from_utf8(slice).map_err(|_| "invalid utf-8 in TDDR2".to_string())?;
        Ok(s.to_string())
    };

    if count > (bytes.len() - cur) / 45 + 1 {
        return Err("implausible dir count in TDDR2".to_string());
    }
    let mut out = Vec::with_capacity(count);
    for _ in 0..count {
        let reference = read_u64(&mut cur)?;
        let parent_ref = read_u64(&mut cur)?;
        let flags_byte = read_u8(&mut cur)?;
        if flags_byte > 1 {
            return Err("invalid flags_unsafe byte in TDDR2".to_string());
        }
        let mtime_ns = read_i64(&mut cur)?;
        let direct_size = read_i64(&mut cur)?;
        let direct_count = read_i64(&mut cur)?;
        let name = read_str(&mut cur)?;
        out.push(CachedDirEntry {
            reference,
            parent_ref,
            path: String::new(),
            parent_path: None,
            name,
            flags_unsafe: flags_byte == 1,
            mtime_ns,
            direct_size,
            direct_count,
            excluded_or_managed: false,
        });
    }
    if cur != bytes.len() {
        return Err("trailing bytes in TDDR2".to_string());
    }
    Ok(out)
}

pub fn write_mft_cache_blobs(
    tx: &Connection,
    cache: &MftCacheData,
    config: &ScanConfig,
    sorted_exclusions: &[String],
    total_skipped: i64,
) -> Result<(), String> {
    let meta = CacheMetaBlob {
        version: 5,
        schema_version: config.schema_version,
        rules_version: config.rules_version,
        locale: config.locale.clone(),
        config_hash: config.config_hash.clone(),
        root: config.roots[0].clone(),
        exclusions: sorted_exclusions.to_vec(),
        scan_now_ns: config.now_ns,
        volume_serial: cache.volume_serial,
        sector_size: cache.sector_size,
        record_size: cache.record_size,
        mft_start_lcn: cache.mft_start_lcn,
        mft_length: cache.mft_length,
        total_skipped,
        mft_read_end_ns: cache.mft_read_end_ns,
    };
    let meta_bytes = serde_json::to_vec(&meta).map_err(|e| e.to_string())?;

    let mut blocks_raw = Vec::with_capacity(cache.block_digests.len() * 16);
    for d in &cache.block_digests {
        blocks_raw.extend_from_slice(d);
    }

    let dirs_bytes = encode_dirs_bin(&cache.dir_entries);
    let splits_bytes = serde_json::to_vec(&cache.split_refs).map_err(|e| e.to_string())?;
    let conflicts_bytes = serde_json::to_vec(&cache.conflict_blocks).map_err(|e| e.to_string())?;
    let age_entries: Vec<AgeBlobEntry> = cache
        .age_sensitive
        .iter()
        .map(|a| AgeBlobEntry {
            path: a.path.clone(),
            block: a.block,
            is_old_tmp: a.is_old_tmp,
            is_downloads: a.is_downloads,
            mtime_ns: a.mtime_ns,
        })
        .collect();
    let age_bytes = serde_json::to_vec(&age_entries).map_err(|e| e.to_string())?;
    let skipped_bytes = serde_json::to_vec(&cache.skipped_by_block).map_err(|e| e.to_string())?;

    let mut stmt = tx
        .prepare("INSERT OR REPLACE INTO scan_cache(key, digest, data) VALUES (?1, ?2, ?3)")
        .map_err(|e| e.to_string())?;
    for (key, raw) in [
        ("meta", meta_bytes.as_slice()),
        ("blocks", blocks_raw.as_slice()),
        ("dirs", dirs_bytes.as_slice()),
        ("splits", splits_bytes.as_slice()),
        ("conflicts", conflicts_bytes.as_slice()),
        ("age_sensitive", age_bytes.as_slice()),
        ("skipped_by_block", skipped_bytes.as_slice()),
    ] {
        let digest = blake3::hash(raw);
        let compressed = compress_blob(raw)?;
        stmt.execute(params![key, digest.as_bytes().as_slice(), compressed])
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

pub fn read_verified_blob(conn: &Connection, key: &str) -> Result<Vec<u8>, String> {
    let (digest, compressed): (Vec<u8>, Vec<u8>) = conn
        .query_row(
            "SELECT digest, data FROM scan_cache WHERE key = ?1",
            params![key],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .map_err(|e| format!("missing cache blob {}: {}", key, e))?;
    let raw = decompress_blob(&compressed)?;
    let actual = blake3::hash(&raw);
    if digest.as_slice() != actual.as_bytes().as_slice() {
        return Err(format!("checksum mismatch for scan_cache blob {}", key));
    }
    Ok(raw)
}

fn compress_blob(raw: &[u8]) -> Result<Vec<u8>, String> {
    let mut enc = DeflateEncoder::new(Vec::with_capacity(raw.len() / 3), Compression::fast());
    enc.write_all(raw).map_err(|e| e.to_string())?;
    enc.finish().map_err(|e| e.to_string())
}

fn decompress_blob(compressed: &[u8]) -> Result<Vec<u8>, String> {
    let mut dec = DeflateDecoder::new(compressed);
    let mut out = Vec::new();
    dec.read_to_end(&mut out).map_err(|e| e.to_string())?;
    Ok(out)
}

pub fn seal_file(db_path: &str) -> Result<(), String> {
    let file = File::open(db_path).map_err(|e| e.to_string())?;
    let _ = file.sync_all();
    let total_len = file.metadata().map_err(|e| e.to_string())?.len();
    let mut reader = BufReader::with_capacity(4 * 1024 * 1024, file);
    let mut hasher = blake3::Hasher::new();
    let mut buf = vec![0u8; 4 * 1024 * 1024];
    loop {
        let n = reader.read(&mut buf).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        hasher.update_rayon(&buf[..n]);
    }
    let hex = hasher.finalize().to_hex().to_string();
    let seal = SealFile {
        version: 1,
        blake3: hex,
        bytes: total_len,
    };
    let seal_path = seal_path_for(db_path);
    let tmp_path = format!("{}.tmp", seal_path);
    {
        let f = File::create(&tmp_path).map_err(|e| e.to_string())?;
        let mut w = BufWriter::new(f);
        serde_json::to_writer(&mut w, &seal).map_err(|e| e.to_string())?;
        w.flush().map_err(|e| e.to_string())?;
        w.get_ref().sync_all().map_err(|e| e.to_string())?;
    }
    fs::rename(&tmp_path, &seal_path).map_err(|e| e.to_string())?;
    Ok(())
}

pub fn verify_and_copy_sealed_db(prev_db: &str, dest_db: &str) -> Result<bool, String> {
    for suffix in ["-wal", "-journal", "-shm"] {
        if Path::new(&format!("{}{}", prev_db, suffix)).exists() {
            return Ok(false);
        }
    }
    let seal_path = seal_path_for(prev_db);
    let seal_text = match fs::read_to_string(&seal_path) {
        Ok(s) => s,
        Err(_) => return Ok(false),
    };
    let seal: SealFile = match serde_json::from_str(&seal_text) {
        Ok(s) => s,
        Err(_) => return Ok(false),
    };
    if seal.version != 1 {
        return Ok(false);
    }
    let src_file = match File::open(prev_db) {
        Ok(f) => f,
        Err(_) => return Ok(false),
    };
    let src_len = match src_file.metadata() {
        Ok(m) => m.len(),
        Err(_) => return Ok(false),
    };
    if src_len != seal.bytes {
        return Ok(false);
    }

    let mut reader = BufReader::with_capacity(4 * 1024 * 1024, src_file);
    let dst_file = File::create(dest_db).map_err(|e| e.to_string())?;
    let mut writer = BufWriter::with_capacity(4 * 1024 * 1024, dst_file);
    let mut hasher = blake3::Hasher::new();
    let mut buf = vec![0u8; 4 * 1024 * 1024];
    let mut copied: u64 = 0;

    loop {
        let n = reader.read(&mut buf).map_err(|e| e.to_string())?;
        if n == 0 {
            break;
        }
        hasher.update_rayon(&buf[..n]);
        writer.write_all(&buf[..n]).map_err(|e| e.to_string())?;
        copied += n as u64;
    }
    writer.flush().map_err(|e| e.to_string())?;
    drop(writer);

    if copied != seal.bytes || hasher.finalize().to_hex().as_str() != seal.blake3.as_str() {
        let _ = fs::remove_file(dest_db);
        return Ok(false);
    }
    Ok(true)
}
