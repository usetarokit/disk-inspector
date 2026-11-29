use crate::classifier::{AdviceCode, Classifier};
use crate::config::PreviewStats;
use std::collections::HashMap;

pub const DAY_NS: i64 = 86_400_000_000_000;
pub const MAX_ISSUES: usize = 200;

pub struct StringPool {
    strings: Vec<String>,
    map: HashMap<String, u32>,
}

impl StringPool {
    pub fn new() -> Self {
        Self {
            strings: Vec::with_capacity(256),
            map: HashMap::with_capacity(256),
        }
    }

    pub fn intern_str(&mut self, s: &str) -> u32 {
        if let Some(&id) = self.map.get(s) {
            return id;
        }
        let owned = s.to_string();
        let id = self.strings.len() as u32;
        self.map.insert(owned.clone(), id);
        self.strings.push(owned);
        id
    }

    pub fn as_slice(&self) -> &[String] {
        &self.strings
    }
}

#[derive(Debug, Clone)]
pub struct FolderNode {
    pub path: String,
    pub parent: Option<String>,
    pub size: i64,
    pub count: i64,
    pub depth: u16,
    pub is_downloads: bool,
}

#[derive(Debug, Clone)]
pub struct FileRow {
    pub folder_idx: u32,
    pub name: Box<str>,
    pub ext: Box<str>,
    pub kind: &'static str,
    pub advice: AdviceCode,
    pub what_id: u32,
    pub reason_id: u32,
    pub size: i64,
    pub mtime: i64,
    pub ctime: i64,
    pub block: i32,
}

#[derive(Debug, Clone)]
pub struct IssueRow {
    pub path: String,
    pub reason: String,
    pub block: i32,
}

#[derive(Debug, Clone)]
pub struct AgeSensitiveEntry {
    pub path: String,
    pub block: i32,
    pub is_old_tmp: bool,
    pub is_downloads: bool,
    pub mtime_ns: i64,
}

pub struct MftCacheData {
    pub volume_serial: u64,
    pub sector_size: u32,
    pub record_size: u32,
    pub mft_start_lcn: i64,
    pub mft_length: i64,
    pub block_digests: Vec<[u8; 16]>,
    /// Unix ns when the MFT read behind `block_digests` finished (0 = unknown).
    pub mft_read_end_ns: i64,
    pub dir_entries: Vec<CachedDirEntry>,
    pub split_refs: Vec<(u64, i32)>,
    pub conflict_blocks: Vec<i32>,
    pub age_sensitive: Vec<AgeSensitiveEntry>,
    pub skipped_by_block: Vec<(i32, i64)>,
}

#[derive(Debug, Clone, serde::Serialize, serde::Deserialize)]
pub struct CachedDirEntry {
    pub reference: u64,
    pub parent_ref: u64,
    pub path: String,
    pub parent_path: Option<String>,
    pub name: String,
    pub flags_unsafe: bool,
    pub mtime_ns: i64,
    pub direct_size: i64,
    pub direct_count: i64,
    #[serde(skip)]
    pub excluded_or_managed: bool,
}

pub struct ScanResult {
    pub pool: StringPool,
    pub folders: Vec<FolderNode>,
    pub files: Vec<FileRow>,
    pub issues: Vec<IssueRow>,
    pub total_skipped: i64,
    pub total_files: i64,
    pub total_bytes: i64,
    pub mft_cache: Option<MftCacheData>,
}

impl ScanResult {
    pub fn compute_stats_and_preview_indices(&self, now_ns: i64) -> (PreviewStats, Vec<usize>) {
        use std::cmp::Reverse;
        use std::collections::{BinaryHeap, HashSet};

        let cut30 = now_ns - 30 * DAY_NS;
        let cut90 = now_ns - 90 * DAY_NS;
        let cut365 = now_ns - 365 * DAY_NS;
        let mut by_kind_map: HashMap<&'static str, (i64, i64)> = HashMap::with_capacity(16);
        let mut by_age = [(0i64, 0i64); 4];
        let mut by_advice: HashMap<String, (i64, i64)> = HashMap::from([
            ("green".to_string(), (0, 0)),
            ("amber".to_string(), (0, 0)),
            ("red".to_string(), (0, 0)),
        ]);
        let mut green_bytes = 0i64;

        let mut largest: BinaryHeap<Reverse<(i64, usize)>> = BinaryHeap::with_capacity(5001);
        let mut green: BinaryHeap<Reverse<(i64, usize)>> = BinaryHeap::with_capacity(1501);
        let mut dl: BinaryHeap<Reverse<(i64, usize)>> = BinaryHeap::with_capacity(1001);

        for (idx, f) in self.files.iter().enumerate() {
            let k = by_kind_map.entry(f.kind).or_insert((0, 0));
            k.0 += f.size;
            k.1 += 1;
            let bin = if f.mtime > cut30 {
                0
            } else if f.mtime > cut90 {
                1
            } else if f.mtime > cut365 {
                2
            } else {
                3
            };
            by_age[bin].0 += f.size;
            by_age[bin].1 += 1;
            let a = by_advice.get_mut(f.advice.as_str()).unwrap();
            a.0 += f.size;
            a.1 += 1;

            largest.push(Reverse((f.size, idx)));
            if largest.len() > 5000 {
                largest.pop();
            }
            if f.advice == AdviceCode::Green {
                green_bytes += f.size;
                green.push(Reverse((f.size, idx)));
                if green.len() > 1500 {
                    green.pop();
                }
            }
            if self.folders[f.folder_idx as usize].is_downloads {
                dl.push(Reverse((f.size, idx)));
                if dl.len() > 1000 {
                    dl.pop();
                }
            }
        }
        let mut by_kind: Vec<(String, i64, i64)> = by_kind_map
            .into_iter()
            .map(|(k, (s, c))| (k.to_string(), s, c))
            .collect();
        by_kind.sort_by(|a, b| b.1.cmp(&a.1));
        by_kind.truncate(8);

        let mut chosen: HashSet<usize> = HashSet::with_capacity(8192);
        for Reverse((_, idx)) in largest.into_iter().chain(green).chain(dl) {
            chosen.insert(idx);
        }
        let mut preview_indices: Vec<usize> = chosen.into_iter().collect();
        preview_indices.sort_unstable_by(|&a, &b| self.files[b].size.cmp(&self.files[a].size).then_with(|| a.cmp(&b)));

        let stats = PreviewStats {
            count: self.total_files,
            total: self.total_bytes,
            skipped: self.total_skipped,
            green_bytes,
            by_kind,
            by_age,
            by_advice,
        };
        (stats, preview_indices)
    }
}

pub fn join_win(dir: &str, name: &str) -> String {
    if dir.ends_with('\\') || dir.ends_with('/') {
        let mut s = String::with_capacity(dir.len() + name.len());
        s.push_str(dir);
        s.push_str(name);
        s
    } else {
        let mut s = String::with_capacity(dir.len() + 1 + name.len());
        s.push_str(dir);
        s.push('\\');
        s.push_str(name);
        s
    }
}

pub fn extended_win(path: &str) -> String {
    if path.starts_with("\\\\?\\") {
        path.to_string()
    } else if let Some(rest) = path.strip_prefix("\\\\") {
        format!("\\\\?\\UNC\\{}", rest)
    } else {
        format!("\\\\?\\{}", path)
    }
}

pub fn plain_win(path: &str) -> String {
    if let Some(rest) = path.strip_prefix("\\\\?\\UNC\\") {
        format!("\\\\{}", rest)
    } else if let Some(rest) = path.strip_prefix("\\\\?\\") {
        rest.to_string()
    } else {
        path.to_string()
    }
}

pub fn is_unsafe_attrs(attrs: u32, reparse_tag: u32) -> bool {
    const REPARSE: u32 = 0x400;
    const OFFLINE_RECALL: u32 = 0x1000 | 0x40000 | 0x400000;
    const CLOUD_TAG: u32 = 0x9000_001A;
    const CLOUD_TAG_MASK: u32 = 0xFFFF_0FFF;
    if (attrs & REPARSE) != 0
        && (reparse_tag & CLOUD_TAG_MASK) == CLOUD_TAG
        && (attrs & OFFLINE_RECALL) == 0
    {
        return false;
    }
    (attrs & (REPARSE | OFFLINE_RECALL)) != 0
}

pub fn filetime_to_ns(ft: u64) -> i64 {
    const FILETIME_EPOCH: i128 = 116_444_736_000_000_000;
    if ft == 0 {
        return 0;
    }
    let val = (ft as i128 - FILETIME_EPOCH) * 100;
    if val >= i64::MIN as i128 && val <= i64::MAX as i128 {
        val as i64
    } else {
        0
    }
}

pub fn age_sensitive_flag(classifier: &Classifier, info: &crate::classifier::FolderInfo, lower: &str, ext: &str) -> (bool, bool, bool) {
    let kind_code = crate::classifier::ext_kind(ext);
    let is_old_tmp = ext == ".tmp" || ext == ".temp" || lower.starts_with("~$");
    let is_dl = info.roots.personal.as_ref().map(|p| p.key.as_ref()) == Some("downloads")
        && (kind_code == "installer" || kind_code == "archive");
    let _ = classifier;
    (is_old_tmp || is_dl, is_old_tmp, is_dl)
}

pub fn to_wide_null(s: &str) -> Vec<u16> {
    use std::os::windows::ffi::OsStrExt;
    std::ffi::OsStr::new(s)
        .encode_wide()
        .chain(std::iter::once(0))
        .collect()
}

pub fn wide_to_string(slice: &[u16]) -> String {
    let end = slice.iter().position(|&c| c == 0).unwrap_or(slice.len());
    String::from_utf16_lossy(&slice[..end])
}
