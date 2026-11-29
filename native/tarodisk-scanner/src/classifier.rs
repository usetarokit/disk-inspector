use std::borrow::Cow;
use std::collections::HashMap;
use std::sync::Arc;

use crate::config::{PolicyConfig, VerdictStrings};

pub fn fast_to_lowercase(s: &str) -> String {
    if s.is_ascii() {
        s.to_ascii_lowercase()
    } else {
        s.to_lowercase()
    }
}

pub fn is_downloads_folder(info: &FolderInfo) -> bool {
    info.roots.personal.as_ref().map(|p| p.key.as_ref()) == Some("downloads")
}

pub const GREEN: &str = "green";
pub const AMBER: &str = "amber";
pub const RED: &str = "red";
pub const DAY_NS: f64 = 86_400_000_000_000.0;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AdviceCode {
    Green,
    Amber,
    Red,
}

impl AdviceCode {
    pub fn as_str(self) -> &'static str {
        match self {
            AdviceCode::Green => GREEN,
            AdviceCode::Amber => AMBER,
            AdviceCode::Red => RED,
        }
    }
}

pub fn split_ext(lower_name: &str) -> &str {
    let trimmed = lower_name.trim_start_matches('.');
    let lead = lower_name.len() - trimmed.len();
    match trimmed.rfind('.') {
        Some(pos) => &lower_name[lead + pos..],
        None => "",
    }
}

pub fn normal_win_path(path: &str) -> String {
    let mut s = path.replace('/', "\\");
    if let Some(rest) = s.strip_prefix("\\\\?\\UNC\\") {
        s = format!("\\\\{}", rest);
    } else if let Some(rest) = s.strip_prefix("\\\\?\\") {
        s = rest.to_string();
    }
    let lower = s.to_lowercase();
    let bytes = lower.as_bytes();
    if bytes.len() == 3 && bytes[1] == b':' && bytes[2] == b'\\' {
        return lower;
    }
    let trimmed = lower.trim_end_matches('\\');
    if trimmed.len() == 2 && trimmed.as_bytes()[1] == b':' {
        format!("{}\\", trimmed)
    } else if trimmed.is_empty() && lower.starts_with('\\') {
        "\\".to_string()
    } else {
        trimmed.to_string()
    }
}

pub fn split_win_parts(path: &str) -> Vec<&str> {
    let bytes = path.as_bytes();
    let mut parts = Vec::with_capacity(8);
    if bytes.len() >= 3 && bytes[1] == b':' && (bytes[2] == b'\\' || bytes[2] == b'/') {
        parts.push(&path[..3]);
        for seg in path[3..].split(['\\', '/']) {
            if !seg.is_empty() {
                parts.push(seg);
            }
        }
        return parts;
    }
    if let Some(rest) = path.strip_prefix("\\\\") {
        // UNC: \\server\share\...
        let mut iter = rest.splitn(3, ['\\', '/']);
        if let (Some(srv), Some(share)) = (iter.next(), iter.next()) {
            let root_len = 2 + srv.len() + 1 + share.len();
            let with_sep = if path.len() > root_len { root_len + 1 } else { root_len };
            parts.push(&path[..with_sep.min(path.len())]);
            if let Some(tail) = iter.next() {
                for seg in tail.split(['\\', '/']) {
                    if !seg.is_empty() {
                        parts.push(seg);
                    }
                }
            }
            return parts;
        }
    }
    for seg in path.split(['\\', '/']) {
        if !seg.is_empty() {
            parts.push(seg);
        }
    }
    parts
}

pub fn within_norm(location: &str, root: &str) -> bool {
    if location == root {
        return true;
    }
    let prefix = root.trim_end_matches('\\');
    if !location.starts_with(prefix) {
        return false;
    }
    matches!(location.as_bytes().get(prefix.len()), Some(b'\\'))
}

#[derive(Debug, Clone)]
pub struct CacheMatch {
    pub advice: AdviceCode,
    pub name: Arc<str>,
    pub reason: Arc<str>,
    pub rank: (u8, usize),
}

#[derive(Debug, Clone)]
pub struct RedMatch {
    pub label: Arc<str>,
    pub rank: (u8, usize),
}

#[derive(Debug, Clone)]
pub struct PersonalMatch {
    pub key: Arc<str>,
    pub rank: usize,
}

#[derive(Debug, Clone, Default)]
pub struct InheritedRoots {
    pub cache: Option<CacheMatch>,
    pub red: Option<RedMatch>,
    pub appdata: bool,
    pub personal: Option<PersonalMatch>,
}

#[derive(Debug, Clone, Default)]
struct RootHit {
    cache: Option<CacheMatch>,
    red: Option<RedMatch>,
    appdata: bool,
    personal: Option<PersonalMatch>,
}

#[derive(Debug, Clone)]
pub struct FolderInfo {
    pub roots: InheritedRoots,
    pub cloud: bool,
    pub dependency: Option<String>,
    pub game: Option<String>,
    pub hf: Option<(bool, String)>, // (is_dataset, repo)
    pub model_category: Option<String>,
    pub comfy: Option<ComfyKind>,
    pub has_build: bool,
    pub has_pycache: bool,
    pub ollama: bool,
    pub lmstudio: bool,
    pub depth: usize,
    pub has_docker_part: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ComfyKind {
    Temp,
    Output,
}

pub struct FolderPathBuffer {
    pub orig: Vec<String>,
    pub lower: Vec<String>,
}

impl FolderPathBuffer {
    pub fn from_path(path: &str) -> Self {
        let orig: Vec<String> = split_win_parts(path)
            .into_iter()
            .map(|s| s.to_string())
            .collect();
        let lower: Vec<String> = orig.iter().skip(1).map(|s| s.to_lowercase()).collect();
        Self { orig, lower }
    }
}

pub struct Classifier {
    strings: VerdictStrings,
    shader_roots: Vec<String>,
    shader_name: Arc<str>,
    shader_reason: Arc<str>,
    green_roots: Vec<(String, Arc<str>, Arc<str>)>,
    amber_roots: Vec<(String, Arc<str>, Arc<str>)>,
    red_roots: Vec<(String, Arc<str>)>,
    program_data: String,
    program_data_label: Arc<str>,
    appdata: String,
    personal: Vec<(String, Arc<str>)>,
    root_map: HashMap<String, RootHit>,
    pub now_ns: i64,
}

impl Classifier {
    pub fn new(policy: &PolicyConfig, now_ns: i64) -> Self {
        let mut root_map: HashMap<String, RootHit> = HashMap::new();
        let shader_name: Arc<str> = Arc::from(policy.shader_name.as_str());
        let shader_reason: Arc<str> = Arc::from(policy.shader_reason.as_str());
        let mut shader_roots = Vec::with_capacity(policy.shader_roots.len());
        for (idx, r) in policy.shader_roots.iter().enumerate() {
            let nr = normal_win_path(r);
            shader_roots.push(nr.clone());
            let entry = root_map.entry(nr).or_default();
            let m = CacheMatch {
                advice: AdviceCode::Amber,
                name: shader_name.clone(),
                reason: shader_reason.clone(),
                rank: (0, idx),
            };
            if entry.cache.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.cache = Some(m);
            }
        }
        let mut green_roots = Vec::with_capacity(policy.green_roots.len());
        for (idx, r) in policy.green_roots.iter().enumerate() {
            let nr = normal_win_path(&r.root);
            let name: Arc<str> = Arc::from(r.name.as_str());
            let reason: Arc<str> = Arc::from(r.reason.as_str());
            green_roots.push((nr.clone(), name.clone(), reason.clone()));
            let entry = root_map.entry(nr).or_default();
            let m = CacheMatch {
                advice: AdviceCode::Green,
                name,
                reason,
                rank: (1, idx),
            };
            if entry.cache.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.cache = Some(m);
            }
        }
        let mut amber_roots = Vec::with_capacity(policy.amber_roots.len());
        for (idx, r) in policy.amber_roots.iter().enumerate() {
            let nr = normal_win_path(&r.root);
            let name: Arc<str> = Arc::from(r.name.as_str());
            let reason: Arc<str> = Arc::from(r.reason.as_str());
            amber_roots.push((nr.clone(), name.clone(), reason.clone()));
            let entry = root_map.entry(nr).or_default();
            let m = CacheMatch {
                advice: AdviceCode::Amber,
                name,
                reason,
                rank: (2, idx),
            };
            if entry.cache.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.cache = Some(m);
            }
        }
        let mut red_roots = Vec::with_capacity(policy.red_roots.len());
        for (idx, r) in policy.red_roots.iter().enumerate() {
            let nr = normal_win_path(&r.root);
            let label: Arc<str> = Arc::from(r.label.as_str());
            red_roots.push((nr.clone(), label.clone()));
            let entry = root_map.entry(nr).or_default();
            let m = RedMatch {
                label,
                rank: (0, idx),
            };
            if entry.red.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.red = Some(m);
            }
        }
        let program_data = normal_win_path(&policy.program_data);
        let program_data_label: Arc<str> = Arc::from(policy.program_data_label.as_str());
        {
            let entry = root_map.entry(program_data.clone()).or_default();
            let m = RedMatch {
                label: program_data_label.clone(),
                rank: (1, 0),
            };
            if entry.red.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.red = Some(m);
            }
        }
        let appdata = normal_win_path(&policy.appdata);
        root_map.entry(appdata.clone()).or_default().appdata = true;
        let mut personal = Vec::with_capacity(policy.personal.len());
        for (idx, p) in policy.personal.iter().enumerate() {
            let nr = normal_win_path(&p.root);
            let key: Arc<str> = Arc::from(p.label.as_str());
            personal.push((nr.clone(), key.clone()));
            let entry = root_map.entry(nr).or_default();
            let m = PersonalMatch { key, rank: idx };
            if entry.personal.as_ref().map_or(true, |c| m.rank < c.rank) {
                entry.personal = Some(m);
            }
        }
        Self {
            strings: policy.strings.clone(),
            shader_roots,
            shader_name,
            shader_reason,
            green_roots,
            amber_roots,
            red_roots,
            program_data,
            program_data_label,
            appdata,
            personal,
            root_map,
            now_ns,
        }
    }

    pub fn roots_from_scratch(&self, folder_path: &str) -> InheritedRoots {
        let loc = normal_win_path(folder_path);
        let mut out = InheritedRoots::default();
        for (idx, r) in self.shader_roots.iter().enumerate() {
            if within_norm(&loc, r) {
                out.cache = Some(CacheMatch {
                    advice: AdviceCode::Amber,
                    name: self.shader_name.clone(),
                    reason: self.shader_reason.clone(),
                    rank: (0, idx),
                });
                break;
            }
        }
        if out.cache.is_none() {
            for (idx, (r, name, reason)) in self.green_roots.iter().enumerate() {
                if within_norm(&loc, r) {
                    out.cache = Some(CacheMatch {
                        advice: AdviceCode::Green,
                        name: name.clone(),
                        reason: reason.clone(),
                        rank: (1, idx),
                    });
                    break;
                }
            }
        }
        if out.cache.is_none() {
            for (idx, (r, name, reason)) in self.amber_roots.iter().enumerate() {
                if within_norm(&loc, r) {
                    out.cache = Some(CacheMatch {
                        advice: AdviceCode::Amber,
                        name: name.clone(),
                        reason: reason.clone(),
                        rank: (2, idx),
                    });
                    break;
                }
            }
        }
        for (idx, (r, label)) in self.red_roots.iter().enumerate() {
            if within_norm(&loc, r) {
                out.red = Some(RedMatch {
                    label: label.clone(),
                    rank: (0, idx),
                });
                break;
            }
        }
        if out.red.is_none() && within_norm(&loc, &self.program_data) {
            out.red = Some(RedMatch {
                label: self.program_data_label.clone(),
                rank: (1, 0),
            });
        }
        if out.red.is_none() && within_norm(&loc, &self.appdata) {
            out.appdata = true;
        }
        for (idx, (r, key)) in self.personal.iter().enumerate() {
            if within_norm(&loc, r) {
                out.personal = Some(PersonalMatch {
                    key: key.clone(),
                    rank: idx,
                });
                break;
            }
        }
        out
    }

    pub fn inherit_roots(&self, parent: &InheritedRoots, child_norm: &str) -> InheritedRoots {
        let mut out = parent.clone();
        if let Some(hit) = self.root_map.get(child_norm) {
            if let Some(ref c) = hit.cache {
                if out.cache.as_ref().map_or(true, |cur| c.rank < cur.rank) {
                    out.cache = Some(c.clone());
                }
            }
            if let Some(ref r) = hit.red {
                if out.red.as_ref().map_or(true, |cur| r.rank < cur.rank) {
                    out.red = Some(r.clone());
                }
            }
            if out.red.is_some() {
                out.appdata = false;
            } else if hit.appdata {
                out.appdata = true;
            }
            if let Some(ref p) = hit.personal {
                if out.personal.as_ref().map_or(true, |cur| p.rank < cur.rank) {
                    out.personal = Some(p.clone());
                }
            }
        }
        out
    }

    pub fn folder_from_scratch(&self, folder_path: &str) -> FolderInfo {
        let roots = self.roots_from_scratch(folder_path);
        let buf = FolderPathBuffer::from_path(folder_path);
        self.build_folder_info_with_roots(roots, &buf.orig, &buf.lower)
    }

    pub fn build_folder_info_with_roots(
        &self,
        roots: InheritedRoots,
        original: &[String],
        parts: &[String],
    ) -> FolderInfo {
        let mut info = FolderInfo {
            roots,
            cloud: false,
            dependency: None,
            game: None,
            hf: None,
            model_category: None,
            comfy: None,
            has_build: false,
            has_pycache: false,
            ollama: false,
            lmstudio: false,
            depth: parts.len(),
            has_docker_part: false,
        };
        self.populate_segments(original, parts, &mut info);
        info
    }

    fn populate_segments(&self, original: &[String], parts: &[String], info: &mut FolderInfo) {
        let mut has_appdata_part = false;
        let mut has_programdata_part = false;
        let mut has_stagedbuilds_part = false;
        for p in parts {
            if !info.cloud && is_cloud_part(p) {
                info.cloud = true;
            }
            if p == "appdata" {
                has_appdata_part = true;
            } else if p == "programdata" {
                has_programdata_part = true;
            } else if p == "stagedbuilds" {
                has_stagedbuilds_part = true;
            }
            if p == "docker" {
                info.has_docker_part = true;
            }
        }

        let in_appdata = has_appdata_part || info.roots.appdata;
        for (index, part) in parts.iter().enumerate() {
            let p = part.as_str();
            if info.dependency.is_none() {
                if let Some(dep_lbl) = self.strings.dep_labels.get(p) {
                    info.dependency = Some(dep_lbl.clone());
                }
            }
            if info.game.is_none() && !in_appdata {
                if let Some(platform) = game_platform(p) {
                    let has_sub = index + 1 < parts.len()
                        && game_subfolder_matches(p, parts[index + 1].as_str());
                    let skip = if has_sub { 2 } else { 1 };
                    let pos = index + 1 + skip;
                    let title = original.get(pos).map(String::as_str).unwrap_or("");
                    info.game = Some(if !title.is_empty() {
                        self.strings
                            .game_titled_tpl
                            .replace("{platform}", platform)
                            .replace("{title}", title)
                    } else {
                        self.strings.game_tpl.replace("{platform}", platform)
                    });
                }
            }
            if p == "hub"
                && index > 0
                && parts[index - 1] == "huggingface"
                && parts.len() > index + 1
            {
                let repo = parts[index + 1].as_str();
                if repo.starts_with("models--")
                    || repo.starts_with("datasets--")
                    || repo.starts_with("spaces--")
                {
                    if let Some(raw_repo) = original.get(index + 2) {
                        let (kind, name) = raw_repo.split_once("--").unwrap_or((raw_repo, ""));
                        info.hf = Some((kind == "datasets", name.replace("--", "/")));
                    }
                }
            }
            if p == "models" && parts.len() > index + 1 {
                if let Some(cat_lbl) = self.strings.comfy_cat_labels.get(parts[index + 1].as_str()) {
                    info.model_category = Some(cat_lbl.clone());
                }
            }
            if p.starts_with("comfyui") && parts.len() > index + 1 {
                if parts[index + 1] == "temp" {
                    info.comfy = Some(ComfyKind::Temp);
                } else if parts[index + 1] == "output" {
                    info.comfy = Some(ComfyKind::Output);
                }
            }
            if !info.has_build
                && matches!(
                    p,
                    "obj"
                        | "target"
                        | "build"
                        | "cmake-build-debug"
                        | "cmake-build-release"
                        | ".next"
                        | "dist"
                )
            {
                info.has_build = true;
            }
            if matches!(
                p,
                "__pycache__"
                    | ".pytest_cache"
                    | ".mypy_cache"
                    | ".ruff_cache"
                    | ".ipynb_checkpoints"
            ) {
                info.has_pycache = true;
            }
            if (p == ".ollama" || p == "ollama") && parts[index..].iter().any(|s| s == "blobs") {
                info.ollama = true;
            }
            if matches!(p, ".lmstudio" | "lm-studio" | "lmstudio-community") {
                info.lmstudio = true;
            }
        }

        if info.game.is_none()
            && !in_appdata
            && !has_programdata_part
            && info.roots.personal.is_none()
        {
            let mut standalone_title: Option<String> = None;
            for (index, part) in parts.iter().enumerate() {
                if is_standalone_game(part.as_str()) {
                    let raw = original.get(index + 1).map(String::as_str).unwrap_or("");
                    standalone_title = Some(if part.ends_with("_data") && raw.len() >= 5 {
                        strip_suffix_chars(raw, 5)
                    } else {
                        raw.to_string()
                    });
                    break;
                }
            }
            if standalone_title.is_none() && !has_stagedbuilds_part {
                if let Some(win_no_ed) = parts.iter().position(|s| s == "windowsnoeditor") {
                    standalone_title =
                        Some(standalone_game_title(parts, original, win_no_ed, ""));
                } else {
                    let mut matched_pak = false;
                    for index in 1..parts.len() {
                        let p = parts[index].as_str();
                        if matches!(p, "paks" | "patchpaks" | "tagpatchpaks")
                            && (parts[index - 1] == "content"
                                || parts[..index].iter().any(|s| s == "saved"))
                        {
                            let anchor = if parts[index - 1] == "content" {
                                index - 1
                            } else {
                                parts[..index].iter().position(|s| s == "saved").unwrap()
                            };
                            standalone_title =
                                Some(standalone_game_title(parts, original, anchor, ""));
                            matched_pak = true;
                            break;
                        }
                    }
                    if !matched_pak && parts.len() >= 2 {
                        for index in 0..(parts.len() - 1) {
                            let p = parts[index].as_str();
                            if p.ends_with("_data")
                                && !is_non_game_data_prefix(p)
                                && matches!(
                                    parts[index + 1].as_str(),
                                    "streamingassets"
                                        | "il2cpp_data"
                                        | "persistent"
                                        | "assetbundles"
                                )
                            {
                                let raw = original.get(index + 1).map(String::as_str).unwrap_or("");
                                let fallback = if raw.len() >= 5 {
                                    strip_suffix_chars(raw, 5)
                                } else {
                                    raw.to_string()
                                };
                                standalone_title = Some(standalone_game_title(
                                    parts, original, index, &fallback,
                                ));
                                break;
                            }
                        }
                    }
                }
            }
            if let Some(title) = standalone_title {
                info.game = Some(if !title.is_empty() {
                    self.strings
                        .game_standalone_titled_tpl
                        .replace("{title}", &title)
                } else {
                    self.strings.game_standalone.clone()
                });
            }
        }
    }

    pub fn judge<'a>(
        &'a self,
        name: &str,
        lower: &str,
        ext: &str,
        size: i64,
        mtime_ns: i64,
        info: &'a FolderInfo,
    ) -> (&'static str, Cow<'a, str>, AdviceCode, Cow<'a, str>, bool) {
        let kind_code = ext_kind(ext);
        let age = (self.now_ns - mtime_ns) as f64 / DAY_NS;

        if info.depth <= 1 {
            if let Some(sys) = self.strings.system_files.get(lower) {
                if lower == "memory.dmp" {
                    return ("log", Cow::Borrowed(&sys.what), AdviceCode::Green, Cow::Borrowed(&sys.reason), false);
                }
                return ("system", Cow::Borrowed(&sys.what), AdviceCode::Red, Cow::Borrowed(&sys.reason), false);
            }
        }
        if matches!(ext, ".vhdx" | ".vhd" | ".avhdx") && info.has_docker_part {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.docker_what),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.docker_reason),
                false,
            );
        }
        if matches!(ext, ".vhdx" | ".vhd") && lower == "ext4.vhdx" {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.wsl_what),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.wsl_reason),
                false,
            );
        }
        if kind_code == "vm" {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.vm_what),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.vm_reason),
                false,
            );
        }
        if ext == ".pst" || ext == ".ost" {
            let (adv, reason) = if ext == ".pst" {
                (AdviceCode::Red, Cow::Borrowed(self.strings.outlook_pst_reason.as_str()))
            } else {
                (AdviceCode::Amber, Cow::Borrowed(self.strings.outlook_ost_reason.as_str()))
            };
            return (kind_code, Cow::Borrowed(&self.strings.outlook_what), adv, reason, false);
        }
        if let Some((is_dataset, ref repo)) = info.hf {
            let kind_lbl = if is_dataset {
                self.strings.hf_cat_dataset.as_str()
            } else {
                self.strings.hf_cat_model.as_str()
            };
            let what = Cow::Owned(
                self.strings
                    .hf_what_tpl
                    .replace("{kind}", kind_lbl)
                    .replace("{repo}", repo),
            );
            let reason = Cow::Owned(
                self.strings
                    .hf_reason_tpl
                    .replace("{kind}", kind_lbl)
                    .replace("{repo}", repo),
            );
            return ("model", what, AdviceCode::Amber, reason, false);
        }
        if info.ollama {
            return (
                "model",
                Cow::Borrowed(&self.strings.ollama_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.ollama_reason),
                false,
            );
        }
        if let Some(ref c) = info.roots.cache {
            return (
                "cache",
                Cow::Borrowed(c.name.as_ref()),
                c.advice,
                Cow::Borrowed(c.reason.as_ref()),
                false,
            );
        }
        if info.comfy == Some(ComfyKind::Temp) {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.comfy_temp_what),
                AdviceCode::Green,
                Cow::Borrowed(&self.strings.comfy_temp_reason),
                false,
            );
        }
        if info.comfy == Some(ComfyKind::Output) {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.comfy_output_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.comfy_output_reason),
                false,
            );
        }
        if let Some(ref cat) = info.model_category {
            if is_model_ext(ext) || kind_code == "model" {
                return (
                    "model",
                    Cow::Owned(self.strings.ai_model_cat_what_tpl.replace("{cat}", cat)),
                    AdviceCode::Amber,
                    Cow::Borrowed(&self.strings.ai_model_cat_reason),
                    false,
                );
            }
        }
        if info.lmstudio && is_model_ext(ext) {
            return (
                "model",
                Cow::Borrowed(&self.strings.lmstudio_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.lmstudio_reason),
                false,
            );
        }
        if let Some(ref g) = info.game {
            return (
                "game",
                Cow::Borrowed(g.as_str()),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.game_reason),
                false,
            );
        }
        if info.has_pycache || ext == ".pyc" || ext == ".pyo" {
            return (
                "code",
                Cow::Borrowed(&self.strings.pycache_what),
                AdviceCode::Green,
                Cow::Borrowed(&self.strings.pycache_reason),
                false,
            );
        }
        if let Some(ref dep) = info.dependency {
            return (
                kind_code,
                Cow::Owned(self.strings.dep_what_tpl.replace("{dep}", dep)),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.dep_reason),
                false,
            );
        }
        if let Some(ref red) = info.roots.red {
            return (
                kind_code,
                Cow::Borrowed(red.label.as_ref()),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.red_reason),
                false,
            );
        }
        if matches!(ext, ".dmp" | ".mdmp" | ".hdmp") {
            return (
                "log",
                Cow::Borrowed(&self.strings.dmp_what),
                AdviceCode::Green,
                Cow::Borrowed(&self.strings.dmp_reason),
                false,
            );
        }
        if is_build_ext(ext)
            || (info.has_build
                && matches!(
                    ext,
                    ".dll" | ".exe" | ".lib" | ".a" | ".so" | ".jar" | ".class" | ".map"
                ))
        {
            return (
                "code",
                Cow::Borrowed(&self.strings.build_what),
                AdviceCode::Green,
                Cow::Borrowed(&self.strings.build_reason),
                false,
            );
        }
        if ext == ".tmp" || ext == ".temp" || lower.starts_with("~$") {
            if age > 7.0 {
                return (
                    "cache",
                    Cow::Borrowed(&self.strings.tmp_what),
                    AdviceCode::Green,
                    Cow::Borrowed(&self.strings.tmp_reason),
                    true,
                );
            }
        }
        if (ext == ".log" || ext == ".etl") && size >= 50 * 1024 * 1024 {
            return (
                "log",
                Cow::Borrowed(&self.strings.log_what),
                AdviceCode::Green,
                Cow::Borrowed(&self.strings.log_reason),
                false,
            );
        }
        if info.roots.appdata {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.appdata_what),
                AdviceCode::Red,
                Cow::Borrowed(&self.strings.appdata_reason),
                false,
            );
        }
        if is_downloads_folder(info) && (kind_code == "installer" || kind_code == "archive") {
            if age > 30.0 {
                let what = if kind_code == "installer" {
                    Cow::Borrowed(self.strings.dl_installer_old.as_str())
                } else {
                    Cow::Borrowed(self.strings.dl_archive_old.as_str())
                };
                let days = (age as i64).to_string();
                return (
                    kind_code,
                    what,
                    AdviceCode::Green,
                    Cow::Owned(self.strings.dl_old_reason_tpl.replace("{days}", &days)),
                    true,
                );
            }
            let what = if kind_code == "installer" {
                Cow::Borrowed(self.strings.dl_installer_new.as_str())
            } else {
                Cow::Borrowed(self.strings.dl_archive_new.as_str())
            };
            return (
                kind_code,
                what,
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.dl_new_reason),
                true,
            );
        }
        if is_model_ext(ext) && size >= 100 * 1024 * 1024 {
            return (
                "model",
                Cow::Borrowed(&self.strings.ai_model_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.ai_model_reason),
                false,
            );
        }
        if ext == ".iso" || ext == ".img" || (kind_code == "installer" && ext != ".exe") {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.installer_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.installer_reason),
                false,
            );
        }
        if kind_code == "backup" {
            return (
                kind_code,
                Cow::Borrowed(&self.strings.backup_what),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.backup_reason),
                false,
            );
        }
        let cloud = if info.cloud {
            self.strings.cloud_suffix.as_str()
        } else {
            ""
        };
        if kind_code == "game" {
            return (
                "game",
                Cow::Owned(self.strings.game_file_what_tpl.replace("{cloud}", cloud)),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.game_file_reason),
                false,
            );
        }
        if matches!(kind_code, "video" | "photo" | "audio" | "doc") {
            let kind_lbl = self
                .strings
                .type_labels
                .get(kind_code)
                .map(String::as_str)
                .unwrap_or(kind_code);
            let what = Cow::Owned(
                self.strings
                    .personal_media_what_tpl
                    .replace("{kind}", kind_lbl)
                    .replace("{cloud}", cloud),
            );
            return (
                kind_code,
                what,
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.media_reason),
                false,
            );
        }
        if kind_code == "archive" {
            return (
                kind_code,
                Cow::Owned(self.strings.archive_what_tpl.replace("{cloud}", cloud)),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.archive_reason),
                false,
            );
        }
        if kind_code == "db" {
            return (
                kind_code,
                Cow::Owned(self.strings.db_what_tpl.replace("{cloud}", cloud)),
                AdviceCode::Amber,
                Cow::Borrowed(&self.strings.db_reason),
                false,
            );
        }
        let _ = name;
        let loc = info
            .roots
            .personal
            .as_ref()
            .and_then(|p| self.strings.personal_labels.get(p.key.as_ref()))
            .map(String::as_str)
            .unwrap_or(self.strings.other_label.as_str());
        let what = if cloud.is_empty() {
            Cow::Borrowed(loc)
        } else {
            Cow::Owned(format!("{}{}", loc, cloud))
        };
        (
            kind_code,
            what,
            AdviceCode::Amber,
            Cow::Borrowed(&self.strings.fallback_reason),
            false,
        )
    }
}

fn strip_suffix_chars(s: &str, count: usize) -> String {
    let chars: Vec<char> = s.chars().collect();
    if chars.len() <= count {
        String::new()
    } else {
        chars[..chars.len() - count].iter().collect()
    }
}

fn standalone_game_title(parts: &[String], original: &[String], anchor: usize, fallback: &str) -> String {
    let mut idx = anchor as isize - 1;
    while idx > 0 && is_game_wrapper(parts[idx as usize].as_str()) {
        idx -= 1;
    }
    if idx >= 0 && !is_game_generic_root(parts[idx as usize].as_str()) {
        return original
            .get(idx as usize + 1)
            .cloned()
            .unwrap_or_else(|| fallback.to_string());
    }
    fallback.to_string()
}

fn is_cloud_part(p: &str) -> bool {
    p.starts_with("onedrive")
        || p.starts_with("dropbox")
        || p.starts_with("icloud")
        || p.starts_with("google drive")
        || p.starts_with("googledrive")
        || p.starts_with("box")
}

fn is_game_wrapper(p: &str) -> bool {
    matches!(
        p,
        "client" | "game" | "windows" | "windowsnoeditor" | "win64" | "binaries"
    )
}

fn is_game_generic_root(p: &str) -> bool {
    matches!(
        p,
        "program files"
            | "program files (x86)"
            | "programdata"
            | "games"
            | "users"
            | "appdata"
            | "local"
            | "roaming"
            | "locallow"
    )
}

fn is_non_game_data_prefix(p: &str) -> bool {
    p.starts_with("user_")
        || p.starts_with("app_")
        || p.starts_with("test_")
        || p.starts_with("train_")
        || p.starts_with("model_")
        || p.starts_with("raw_")
        || p.starts_with("temp_")
        || p.starts_with("cache_")
        || p.starts_with("log_")
        || p.starts_with("db_")
        || p.starts_with("web_")
}

fn game_platform(p: &str) -> Option<&'static str> {
    match p {
        "steamapps" => Some("Steam"),
        "epic games" => Some("Epic"),
        "xboxgames" => Some("Xbox"),
        "riot games" => Some("Riot"),
        "gog galaxy" => Some("GOG"),
        "ea games" => Some("EA"),
        "origin games" => Some("EA Origin"),
        "ubisoft game launcher" => Some("Ubisoft"),
        "battle.net" => Some("Battle.net"),
        "hoyoplay" => Some("HoYoPlay"),
        "mihoyo launcher" => Some("miHoYo"),
        "rockstar games" => Some("Rockstar"),
        "kuro games" | "kurogame" => Some("Kuro Games"),
        "gryphlink" | "gryphline" => Some("Gryphline"),
        "hypergryph" => Some("Hypergryph"),
        "wegameapps" => Some("WeGame"),
        "wargaming.net" => Some("Wargaming"),
        "garena" => Some("Garena"),
        "ncsoft" => Some("NCSOFT"),
        "nexon" => Some("Nexon"),
        "pearlabyss" => Some("Pearl Abyss"),
        _ => None,
    }
}

fn game_subfolder_matches(platform_part: &str, next_part: &str) -> bool {
    match platform_part {
        "steamapps" => next_part == "common",
        "wegameapps" => next_part == "rail_apps",
        "hoyoplay"
        | "mihoyo launcher"
        | "gog galaxy"
        | "ubisoft game launcher"
        | "kuro games"
        | "gryphlink"
        | "gryphline"
        | "hypergryph" => next_part == "games",
        _ => false,
    }
}

fn is_standalone_game(p: &str) -> bool {
    matches!(
        p,
        "genshin impact"
            | "genshin impact game"
            | "genshinimpact"
            | "genshinimpact_data"
            | "yuanshen"
            | "yuanshen_data"
            | "原神"
            | "star rail"
            | "star rail games"
            | "honkai star rail"
            | "honkai_star_rail"
            | "starrail"
            | "starrail_data"
            | "崩壞：星穹鐵道"
            | "崩坏：星穹鐵道"
            | "崩壞星穹鐵道"
            | "崩坏星穹鐵道"
            | "zenlesszonezero"
            | "zenless zone zero"
            | "zenlesszonezero game"
            | "zenlesszonezero_data"
            | "絕區零"
            | "绝区零"
            | "honkai impact 3"
            | "honkai impact 3rd"
            | "bh3"
            | "bh3_data"
            | "崩壞3"
            | "崩坏3"
            | "neverness to everness"
            | "nevernesstoeverness"
            | "異環"
            | "异环"
            | "wuthering waves"
            | "wuthering waves game"
            | "wutheringwaves"
            | "鳴潮"
            | "鸣潮"
            | "arknights endfield"
            | "arknights-endfield"
            | "endfield game"
            | "endfield_data"
            | "明日方舟：終末地"
            | "明日方舟终末地"
            | "tower of fantasy"
            | "toweroffantasy"
            | "幻塔"
            | "punishing gray raven"
            | "戰雙帕彌什"
            | "战双帕弥什"
            | "infinity nikki"
            | "infinitynikki"
            | "無限暖暖"
            | "无限暖暖"
            | "goddess of victory nikke"
            | "nikke"
            | "snowbreak"
            | "snowbreak containment zone"
            | "塵白禁區"
            | "尘白禁区"
            | "where winds meet"
            | "燕雲十六聲"
            | "燕云十六声"
            | "black desert"
            | "black desert online"
            | "黑色沙漠"
            | "final fantasy xiv"
            | "final fantasy xiv - a realm reborn"
            | "league of legends"
            | "valorant"
            | "world of warcraft"
            | "diablo iv"
            | "overwatch"
            | "path of exile"
            | "path of exile 2"
            | "warframe"
            | "escape from tarkov"
            | "star citizen"
            | "robertsspaceindustries"
            | "maplestory"
            | "maple story"
            | "osu!"
    )
}

pub fn is_model_ext(ext: &str) -> bool {
    matches!(
        ext,
        ".safetensors" | ".sft" | ".ckpt" | ".pt" | ".pth" | ".gguf" | ".onnx" | ".bin" | ".ggml"
    )
}

pub fn is_build_ext(ext: &str) -> bool {
    matches!(
        ext,
        ".obj"
            | ".o"
            | ".pdb"
            | ".ilk"
            | ".pch"
            | ".ipch"
            | ".tlog"
            | ".idb"
            | ".iobj"
            | ".ipdb"
            | ".exp"
            | ".lastbuildstate"
    )
}

pub fn ext_kind(ext: &str) -> &'static str {
    match ext {
        ".ucas" | ".utoc" | ".ushaderprecache" | ".uasset" | ".umap" | ".upk" | ".ba2"
        | ".bsa" | ".esm" | ".esp" | ".esl" | ".vpk" | ".rpf" | ".ggpk" | ".usm" | ".bk2"
        | ".bik" | ".cpk" | ".wem" | ".bnk" => "game",
        ".mp4" | ".mkv" | ".mov" | ".avi" | ".wmv" | ".m4v" | ".webm" | ".mts" | ".m2ts"
        | ".mpg" | ".mpeg" | ".flv" => "video",
        ".jpg" | ".jpeg" | ".png" | ".gif" | ".webp" | ".heic" | ".heif" | ".tiff" | ".raw"
        | ".dng" | ".cr2" | ".nef" | ".arw" | ".psd" | ".psb" | ".ai" | ".svg" => "photo",
        ".mp3" | ".wav" | ".flac" | ".aac" | ".m4a" | ".ogg" | ".opus" | ".aiff" => "audio",
        ".zip" | ".rar" | ".7z" | ".tar" | ".gz" | ".bz2" | ".xz" | ".zst" | ".tgz" => "archive",
        ".iso" | ".img" | ".msi" | ".msix" | ".msixbundle" | ".appx" | ".exe" | ".cab" => {
            "installer"
        }
        ".vhd" | ".vhdx" | ".vmdk" | ".vdi" | ".qcow" | ".qcow2" | ".ova" | ".ovf" | ".avhdx" => {
            "vm"
        }
        ".bak" | ".backup" | ".tib" | ".wim" | ".esd" | ".pst" | ".ost" | ".bkf" => "backup",
        ".db" | ".sqlite" | ".sqlite3" | ".mdb" | ".accdb" | ".ldf" | ".mdf" | ".sql"
        | ".parquet" | ".h5" | ".feather" | ".csv" | ".arrow" | ".npy" | ".npz" => "db",
        ".pdf" | ".doc" | ".docx" | ".ppt" | ".pptx" | ".xls" | ".xlsx" | ".txt" | ".md"
        | ".rtf" | ".odt" | ".epub" => "doc",
        ".py" | ".js" | ".ts" | ".tsx" | ".c" | ".cpp" | ".cs" | ".rs" | ".go" | ".json"
        | ".ipynb" | ".sln" | ".blend" | ".prproj" | ".aep" | ".drp" => "code",
        ".gguf" | ".safetensors" | ".sft" | ".pt" | ".onnx" | ".ckpt" | ".pth" | ".pak"
        | ".bundle" | ".asset" | ".unitypackage" => "model",
        ".log" | ".dmp" | ".mdmp" | ".etl" | ".hdmp" => "log",
        _ => "other",
    }
}
