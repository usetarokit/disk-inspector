use std::collections::HashSet;
use std::fs;
use std::io::{self, BufWriter, Write};
use std::path::Path;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant};

use rayon::prelude::*;
use serde::{Deserialize, Serialize};
use windows_sys::Win32::Foundation::{ERROR_FILE_NOT_FOUND, HANDLE, INVALID_HANDLE_VALUE};
use windows_sys::Win32::Storage::FileSystem::{
    FindClose, FindExInfoBasic, FindExSearchNameMatch, FindFirstFileExW, FindNextFileW,
    FILE_ATTRIBUTE_DIRECTORY, FILE_ATTRIBUTE_REPARSE_POINT, FIND_FIRST_EX_LARGE_FETCH,
    WIN32_FIND_DATAW,
};

use crate::classifier::{fast_to_lowercase, normal_win_path, within_norm};
use crate::model::{extended_win, filetime_to_ns, is_unsafe_attrs, join_win, plain_win, to_wide_null, wide_to_string};

const DAY_SECS: i64 = 86_400;

const PROJECT_SKIP: &[&str] = &[
    ".git",
    ".hg",
    ".svn",
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "recovery",
    ".cache",
    "site-packages",
    "steamapps",
    "steamlibrary",
    "epic games",
    "xboxgames",
    "windowsapps",
    "riot games",
    "$windows.~bt",
    ".nuget",
    ".gradle",
    ".m2",
    ".cargo",
    ".rustup",
    ".vscode",
    ".cursor",
    "go",
    "scoop",
    ".bun",
    ".npm",
    ".pnpm-store",
    ".yarn",
    ".deno",
    ".pub-cache",
    ".nvm",
    ".volta",
    "node_modules",
];

#[derive(Deserialize)]
struct MeasureTask {
    id: String,
    roots: Vec<String>,
    cutoff_ns: Option<i64>,
}

#[derive(Deserialize)]
struct MeasureConfig {
    tasks: Vec<MeasureTask>,
    #[serde(default)]
    exclusions: Vec<String>,
}

#[derive(Serialize)]
struct MeasuredEvent<'a> {
    event: &'static str,
    id: &'a str,
    size: i64,
    files: i64,
    eligible: i64,
}

#[derive(Deserialize)]
struct ProjectsConfig {
    roots: Vec<String>,
    #[serde(default)]
    exclusions: Vec<String>,
    now_secs: f64,
}

#[derive(Serialize)]
struct ArtifactEvent {
    event: &'static str,
    path: String,
    project: String,
    name: String,
    stack: &'static str,
    label_key: &'static str,
    label_named: bool,
    rebuild: &'static str,
    rebuild_is_key: bool,
    heavy: bool,
    size: i64,
    files: i64,
    idle_days: i64,
}

#[inline]
fn filetime_to_secs(hi: u32, lo: u32) -> f64 {
    let ft = ((hi as u64) << 32) | (lo as u64);
    (filetime_to_ns(ft) as f64) / 1_000_000_000.0
}

#[inline]
fn find_data_attrs_and_size(data: &WIN32_FIND_DATAW) -> (u32, u32, bool, i64, i64) {
    let attrs = data.dwFileAttributes;
    let is_dir = (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0;
    let tag = if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
        data.dwReserved0
    } else {
        0
    };
    let sz = ((data.nFileSizeHigh as i64) << 32) | (data.nFileSizeLow as i64);
    let ft = ((data.ftLastWriteTime.dwHighDateTime as u64) << 32)
        | (data.ftLastWriteTime.dwLowDateTime as u64);
    (attrs, tag, is_dir, sz, filetime_to_ns(ft))
}

struct FindGuard(HANDLE);
impl Drop for FindGuard {
    fn drop(&mut self) {
        if self.0 != INVALID_HANDLE_VALUE && !self.0.is_null() {
            unsafe { FindClose(self.0) };
        }
    }
}

#[inline]
fn is_excluded_within(entry_path: &str, exclusions: &[String]) -> bool {
    if exclusions.is_empty() {
        return false;
    }
    let norm = normal_win_path(entry_path);
    exclusions.iter().any(|ex| within_norm(&norm, ex))
}

fn measure_single_dir(
    dir_path: &str,
    cutoff_ns: Option<i64>,
    exclusions: &[String],
    cancel: &AtomicBool,
    parallel_children: bool,
) -> (i64, i64, i64) {
    let mut stack = vec![plain_win(dir_path)];
    let mut total_size: i64 = 0;
    let mut total_files: i64 = 0;
    let mut total_eligible: i64 = 0;
    let mut top_subdirs: Option<Vec<String>> = if parallel_children {
        Some(Vec::new())
    } else {
        None
    };

    while let Some(folder) = stack.pop() {
        if cancel.load(Ordering::Relaxed) {
            break;
        }
        if is_excluded_within(&folder, exclusions) {
            continue;
        }
        let pattern = extended_win(&join_win(&folder, "*"));
        let wide_pattern = to_wide_null(&pattern);
        let mut data: WIN32_FIND_DATAW = unsafe { std::mem::zeroed() };
        let handle = unsafe {
            FindFirstFileExW(
                wide_pattern.as_ptr(),
                FindExInfoBasic,
                &mut data as *mut _ as *mut _,
                FindExSearchNameMatch,
                std::ptr::null(),
                FIND_FIRST_EX_LARGE_FETCH,
            )
        };
        if handle == INVALID_HANDLE_VALUE || handle.is_null() {
            top_subdirs = None;
            continue;
        }
        let _guard = FindGuard(handle);
        loop {
            if cancel.load(Ordering::Relaxed) {
                break;
            }
            let name = wide_to_string(&data.cFileName);
            if name != "." && name != ".." {
                let (attrs, tag, is_dir, sz, mtime_ns) = find_data_attrs_and_size(&data);
                if !is_unsafe_attrs(attrs, tag) {
                    let entry_path = join_win(&folder, &name);
                    if !is_excluded_within(&entry_path, exclusions) {
                        if is_dir {
                            if let Some(ref mut tops) = top_subdirs {
                                tops.push(entry_path);
                            } else {
                                stack.push(entry_path);
                            }
                        } else {
                            total_size += sz;
                            total_files += 1;
                            if cutoff_ns.map_or(true, |cut| mtime_ns <= cut) {
                                total_eligible += sz;
                            }
                        }
                    }
                }
            }
            if unsafe { FindNextFileW(handle, &mut data) } == 0 {
                break;
            }
        }
        if let Some(subs) = top_subdirs.take() {
            if subs.len() >= 4 {
                let sub_totals: Vec<(i64, i64, i64)> = subs
                    .par_iter()
                    .map(|sub| measure_single_dir(sub, cutoff_ns, exclusions, cancel, false))
                    .collect();
                for (s, f, e) in sub_totals {
                    total_size += s;
                    total_files += f;
                    total_eligible += e;
                }
            } else {
                stack.extend(subs);
            }
        }
    }
    (total_size, total_files, total_eligible)
}

pub fn run_measure_dirs(config_path: &str, cancel: &AtomicBool) -> i32 {
    let raw = match fs::read_to_string(config_path) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("Failed to read measure config: {}", e);
            return 1;
        }
    };
    let cfg: MeasureConfig = match serde_json::from_str(&raw) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("Invalid measure config: {}", e);
            return 1;
        }
    };
    let exclusions: Vec<String> = cfg
        .exclusions
        .iter()
        .map(|e| normal_win_path(e))
        .collect();
    let stdout = Mutex::new(BufWriter::new(io::stdout()));

    cfg.tasks.par_iter().for_each(|task| {
        if cancel.load(Ordering::Relaxed) {
            return;
        }
        let mut t_size: i64 = 0;
        let mut t_files: i64 = 0;
        let mut t_eligible: i64 = 0;
        if task.roots.len() > 1 {
            let parts: Vec<(i64, i64, i64)> = task
                .roots
                .par_iter()
                .map(|r| measure_single_dir(r, task.cutoff_ns, &exclusions, cancel, false))
                .collect();
            for (s, f, e) in parts {
                t_size += s;
                t_files += f;
                t_eligible += e;
            }
        } else if let Some(r) = task.roots.first() {
            let (s, f, e) = measure_single_dir(r, task.cutoff_ns, &exclusions, cancel, true);
            t_size = s;
            t_files = f;
            t_eligible = e;
        }
        if !cancel.load(Ordering::Relaxed) {
            let ev = MeasuredEvent {
                event: "measured",
                id: &task.id,
                size: t_size,
                files: t_files,
                eligible: t_eligible,
            };
            if let Ok(line) = serde_json::to_string(&ev) {
                let mut out = stdout.lock().unwrap();
                let _ = writeln!(out, "{}", line);
                let _ = out.flush();
            }
        }
    });

    let mut out = stdout.lock().unwrap();
    if cancel.load(Ordering::Relaxed) {
        let _ = writeln!(out, r#"{{"event":"cancelled"}}"#);
        let _ = out.flush();
        return 2;
    }
    let _ = writeln!(out, r#"{{"event":"complete"}}"#);
    let _ = out.flush();
    0
}

struct ProjectMatch {
    stack: &'static str,
    label_key: &'static str,
    label_named: bool,
    rebuild: &'static str,
    rebuild_is_key: bool,
    heavy: bool,
}

#[inline]
fn has_ext(names: &HashSet<String>, suffixes: &[&str]) -> bool {
    names
        .iter()
        .any(|n| suffixes.iter().any(|suf| n.ends_with(suf)))
}

#[inline]
fn child_is_file(folder: &str, name: &str, marker: &str) -> bool {
    Path::new(&join_win(folder, name)).join(marker).is_file()
}

fn match_project_artifact(
    name: &str,
    lower: &str,
    folder: &str,
    names: &HashSet<String>,
) -> Option<ProjectMatch> {
    match lower {
        "__pycache__" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.pycache",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".pytest_cache" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.pytest",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".mypy_cache" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.mypy",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".ruff_cache" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.ruff",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".tox" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.tox",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".nox" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.nox",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".hypothesis" => {
            return Some(ProjectMatch {
                stack: "Python",
                label_key: "projects.label.hypothesis",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        ".ipynb_checkpoints" => {
            return Some(ProjectMatch {
                stack: "Jupyter",
                label_key: "projects.label.ipynb",
                label_named: false,
                rebuild: "projects.rebuild.auto",
                rebuild_is_key: true,
                heavy: false,
            })
        }
        _ => {}
    }

    if names.contains("package.json") {
        if lower == "node_modules" {
            return Some(ProjectMatch {
                stack: "Node.js",
                label_key: "projects.label.node_modules",
                label_named: false,
                rebuild: "npm install / pnpm install",
                rebuild_is_key: false,
                heavy: true,
            });
        }
        let fw_key = match lower {
            ".next" => Some("projects.label.next"),
            ".nuxt" => Some("projects.label.nuxt"),
            ".svelte-kit" => Some("projects.label.svelte"),
            ".turbo" => Some("projects.label.turbo"),
            ".parcel-cache" => Some("projects.label.parcel"),
            ".angular" => Some("projects.label.angular"),
            ".docusaurus" => Some("projects.label.docusaurus"),
            ".expo" => Some("projects.label.expo"),
            ".vercel" => Some("projects.label.vercel"),
            _ => None,
        };
        if let Some(label_key) = fw_key {
            return Some(ProjectMatch {
                stack: "Node.js",
                label_key,
                label_named: false,
                rebuild: "npm run build / dev",
                rebuild_is_key: false,
                heavy: false,
            });
        }
    }

    if lower == "target" && names.contains("cargo.toml") {
        return Some(ProjectMatch {
            stack: "Rust",
            label_key: "projects.label.cargo",
            label_named: false,
            rebuild: "cargo build",
            rebuild_is_key: false,
            heavy: false,
        });
    }
    if lower == "target" && names.contains("pom.xml") {
        return Some(ProjectMatch {
            stack: "Java",
            label_key: "projects.label.maven",
            label_named: false,
            rebuild: "mvn package",
            rebuild_is_key: false,
            heavy: false,
        });
    }
    if (lower == "bin" || lower == "obj") && has_ext(names, &[".csproj", ".fsproj", ".vbproj"]) {
        return Some(ProjectMatch {
            stack: ".NET",
            label_key: "projects.label.named_build",
            label_named: true,
            rebuild: "dotnet build",
            rebuild_is_key: false,
            heavy: false,
        });
    }
    if lower == ".vs" && has_ext(names, &[".sln", ".slnx"]) {
        return Some(ProjectMatch {
            stack: "Visual Studio",
            label_key: "projects.label.vs",
            label_named: false,
            rebuild: "projects.rebuild.vs_open",
            rebuild_is_key: true,
            heavy: false,
        });
    }
    if matches!(lower, "x64" | "x86" | "arm64" | "debug" | "release")
        && has_ext(names, &[".vcxproj", ".sln"])
    {
        return Some(ProjectMatch {
            stack: "C++",
            label_key: "projects.label.named_build",
            label_named: true,
            rebuild: "projects.rebuild.msbuild",
            rebuild_is_key: true,
            heavy: false,
        });
    }
    if matches!(lower, ".venv" | "venv" | "env" | ".env") && child_is_file(folder, name, "pyvenv.cfg")
    {
        return Some(ProjectMatch {
            stack: "Python",
            label_key: "projects.label.venv",
            label_named: false,
            rebuild: "pip install -r / uv sync",
            rebuild_is_key: false,
            heavy: true,
        });
    }
    if lower.starts_with("cmake-build-") && names.contains("cmakelists.txt") {
        return Some(ProjectMatch {
            stack: "C++",
            label_key: "projects.label.clion_cmake",
            label_named: false,
            rebuild: "projects.rebuild.cmake",
            rebuild_is_key: true,
            heavy: false,
        });
    }
    if lower == "build" {
        if names.contains("cmakelists.txt") && child_is_file(folder, name, "CMakeCache.txt") {
            return Some(ProjectMatch {
                stack: "C++",
                label_key: "projects.label.cmake",
                label_named: false,
                rebuild: "projects.rebuild.cmake",
                rebuild_is_key: true,
                heavy: false,
            });
        }
        if names.contains("build.gradle") || names.contains("build.gradle.kts") {
            return Some(ProjectMatch {
                stack: "Gradle",
                label_key: "projects.label.gradle_build",
                label_named: false,
                rebuild: "gradle build",
                rebuild_is_key: false,
                heavy: false,
            });
        }
        if names.contains("pubspec.yaml") {
            return Some(ProjectMatch {
                stack: "Flutter",
                label_key: "projects.label.flutter_build",
                label_named: false,
                rebuild: "flutter build",
                rebuild_is_key: false,
                heavy: false,
            });
        }
    }
    if lower == ".gradle"
        && ["build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"]
            .iter()
            .any(|k| names.contains(*k))
    {
        return Some(ProjectMatch {
            stack: "Gradle",
            label_key: "projects.label.gradle_cache",
            label_named: false,
            rebuild: "gradle build",
            rebuild_is_key: false,
            heavy: false,
        });
    }
    if lower == ".dart_tool" && names.contains("pubspec.yaml") {
        return Some(ProjectMatch {
            stack: "Flutter",
            label_key: "projects.label.dart_tool",
            label_named: false,
            rebuild: "flutter pub get",
            rebuild_is_key: false,
            heavy: false,
        });
    }
    if lower == ".terraform" && has_ext(names, &[".tf"]) {
        return Some(ProjectMatch {
            stack: "Terraform",
            label_key: "projects.label.terraform",
            label_named: false,
            rebuild: "terraform init",
            rebuild_is_key: false,
            heavy: true,
        });
    }
    if lower == "vendor" && names.contains("composer.json") && !names.contains("go.mod") {
        return Some(ProjectMatch {
            stack: "PHP",
            label_key: "projects.label.composer",
            label_named: false,
            rebuild: "composer install",
            rebuild_is_key: false,
            heavy: true,
        });
    }
    None
}

#[inline]
fn emit_jsonl(stdout: &Mutex<BufWriter<io::Stdout>>, line: &str) {
    let mut out = stdout.lock().unwrap();
    let _ = writeln!(out, "{}", line);
    let _ = out.flush();
}

struct DirEntrySnap {
    name: String,
    lower: String,
    is_dir: bool,
    mtime_secs: f64,
}

fn scan_project_folder<'scope>(
    scope: &rayon::Scope<'scope>,
    folder: String,
    excluded: &'scope HashSet<String>,
    skip_names: &'scope HashSet<&'static str>,
    now_secs: f64,
    cancel: &'scope AtomicBool,
    visited: &'scope AtomicUsize,
    last_progress: &'scope Mutex<Instant>,
    stdout: &'scope Mutex<BufWriter<io::Stdout>>,
) {
    if cancel.load(Ordering::Relaxed) {
        return;
    }
    let count = visited.fetch_add(1, Ordering::Relaxed) + 1;
    if count % 200 == 0 {
        if let Ok(mut lp) = last_progress.try_lock() {
            if lp.elapsed() >= Duration::from_millis(120) {
                *lp = Instant::now();
                if let Ok(line) = serde_json::to_string(&serde_json::json!({
                    "event": "progress",
                    "path": folder,
                })) {
                    emit_jsonl(stdout, &line);
                }
            }
        }
    }

    let pattern = extended_win(&join_win(&folder, "*"));
    let wide_pattern = to_wide_null(&pattern);
    let mut data: WIN32_FIND_DATAW = unsafe { std::mem::zeroed() };
    let handle = unsafe {
        FindFirstFileExW(
            wide_pattern.as_ptr(),
            FindExInfoBasic,
            &mut data as *mut _ as *mut _,
            FindExSearchNameMatch,
            std::ptr::null(),
            FIND_FIRST_EX_LARGE_FETCH,
        )
    };
    if handle == INVALID_HANDLE_VALUE || handle.is_null() {
        let _ = unsafe { windows_sys::Win32::Foundation::GetLastError() } == ERROR_FILE_NOT_FOUND;
        return;
    }

    let mut listing: Vec<DirEntrySnap> = Vec::new();
    let mut names: HashSet<String> = HashSet::new();
    {
        let _guard = FindGuard(handle);
        loop {
            if cancel.load(Ordering::Relaxed) {
                return;
            }
            let name = wide_to_string(&data.cFileName);
            if name != "." && name != ".." {
                let lower = fast_to_lowercase(&name);
                names.insert(lower.clone());
                let attrs = data.dwFileAttributes;
                let tag = if (attrs & FILE_ATTRIBUTE_REPARSE_POINT) != 0 {
                    data.dwReserved0
                } else {
                    0
                };
                if !is_unsafe_attrs(attrs, tag) {
                    listing.push(DirEntrySnap {
                        name,
                        lower,
                        is_dir: (attrs & FILE_ATTRIBUTE_DIRECTORY) != 0,
                        mtime_secs: filetime_to_secs(
                            data.ftLastWriteTime.dwHighDateTime,
                            data.ftLastWriteTime.dwLowDateTime,
                        ),
                    });
                }
            }
            if unsafe { FindNextFileW(handle, &mut data) } == 0 {
                break;
            }
        }
    }

    let mut artifacts: Vec<(String, String, ProjectMatch)> = Vec::new();
    let mut subdirs: Vec<String> = Vec::new();
    let mut latest = 0.0f64;
    for entry in listing {
        if !entry.is_dir {
            if entry.mtime_secs > latest {
                latest = entry.mtime_secs;
            }
            continue;
        }
        let child_path = join_win(&folder, &entry.name);
        if !excluded.is_empty() && excluded.contains(&normal_win_path(&child_path)) {
            continue;
        }
        if let Some(m) = match_project_artifact(&entry.name, &entry.lower, &folder, &names) {
            artifacts.push((child_path, entry.name, m));
        } else {
            if entry.mtime_secs > latest {
                latest = entry.mtime_secs;
            }
            if !skip_names.contains(entry.lower.as_str()) {
                subdirs.push(child_path);
            }
        }
    }

    for sub in subdirs {
        if cancel.load(Ordering::Relaxed) {
            break;
        }
        scope.spawn(move |s| {
            scan_project_folder(
                s,
                sub,
                excluded,
                skip_names,
                now_secs,
                cancel,
                visited,
                last_progress,
                stdout,
            );
        });
    }

    if artifacts.is_empty() || cancel.load(Ordering::Relaxed) {
        return;
    }

    let idle_days = if latest > 0.0 {
        (((now_secs - latest).floor() as i64) / DAY_SECS).max(0)
    } else {
        0
    };
    let empty_excl: [String; 0] = [];
    for (art_path, art_name, m) in artifacts {
        if cancel.load(Ordering::Relaxed) {
            return;
        }
        if let Ok(line) = serde_json::to_string(&serde_json::json!({
            "event": "progress",
            "path": &art_path,
        })) {
            emit_jsonl(stdout, &line);
        }
        let (size, files, _) = measure_single_dir(&art_path, None, &empty_excl, cancel, true);
        if cancel.load(Ordering::Relaxed) {
            return;
        }
        let ev = ArtifactEvent {
            event: "artifact",
            path: art_path,
            project: folder.clone(),
            name: art_name,
            stack: m.stack,
            label_key: m.label_key,
            label_named: m.label_named,
            rebuild: m.rebuild,
            rebuild_is_key: m.rebuild_is_key,
            heavy: m.heavy,
            size,
            files,
            idle_days,
        };
        if let Ok(line) = serde_json::to_string(&ev) {
            emit_jsonl(stdout, &line);
        }
    }
}

pub fn run_scan_projects(config_path: &str, cancel: &AtomicBool) -> i32 {
    let raw = match fs::read_to_string(config_path) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("Failed to read projects config: {}", e);
            return 1;
        }
    };
    let cfg: ProjectsConfig = match serde_json::from_str(&raw) {
        Ok(c) => c,
        Err(e) => {
            eprintln!("Invalid projects config: {}", e);
            return 1;
        }
    };
    let excluded: HashSet<String> = cfg.exclusions.iter().map(|e| normal_win_path(e)).collect();
    let skip_names: HashSet<&'static str> = PROJECT_SKIP.iter().copied().collect();
    let stdout = Mutex::new(BufWriter::new(io::stdout()));
    let visited = AtomicUsize::new(0);
    let last_progress = Mutex::new(Instant::now() - Duration::from_secs(1));

    let excluded_ref = &excluded;
    let skip_ref = &skip_names;
    let stdout_ref = &stdout;
    let visited_ref = &visited;
    let lp_ref = &last_progress;

    rayon::scope(|scope| {
        for root in &cfg.roots {
            if cancel.load(Ordering::Relaxed) {
                break;
            }
            let r = plain_win(root);
            scope.spawn(move |s| {
                scan_project_folder(
                    s,
                    r,
                    excluded_ref,
                    skip_ref,
                    cfg.now_secs,
                    cancel,
                    visited_ref,
                    lp_ref,
                    stdout_ref,
                );
            });
        }
    });

    if cancel.load(Ordering::Relaxed) {
        emit_jsonl(&stdout, r#"{"event":"cancelled"}"#);
        return 2;
    }
    emit_jsonl(&stdout, r#"{"event":"complete"}"#);
    0
}
