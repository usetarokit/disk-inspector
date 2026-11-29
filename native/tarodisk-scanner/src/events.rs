use serde::Serialize;
use serde_json::{json, Value};
use std::io::{self, BufWriter, Stdout, Write};
use std::sync::Mutex;

use crate::config::PreviewStats;

pub struct Emitter {
    out: Mutex<BufWriter<Stdout>>,
}

impl Emitter {
    pub fn new() -> Self {
        Self {
            out: Mutex::new(BufWriter::new(io::stdout())),
        }
    }

    pub fn emit(&self, event: &str, payload: Value) {
        let mut obj = match payload {
            Value::Object(map) => map,
            _ => serde_json::Map::new(),
        };
        obj.insert("event".to_string(), Value::String(event.to_string()));
        if let Ok(line) = serde_json::to_string(&Value::Object(obj)) {
            if let Ok(mut guard) = self.out.lock() {
                let _ = guard.write_all(line.as_bytes());
                let _ = guard.write_all(b"\n");
                let _ = guard.flush();
            }
        }
    }

    pub fn phase(&self, code: &str) {
        self.emit("phase", json!({ "phase": code }));
    }

    pub fn stage(&self, root: &str, message: &str, selected: bool) {
        self.emit(
            "stage",
            json!({ "root": root, "message": message, "selected": selected }),
        );
    }

    pub fn mft_progress(&self, root: &str, done: u64, estimated: u64) {
        self.emit(
            "mft_progress",
            json!({ "root": root, "done": done, "estimated": estimated }),
        );
    }

    pub fn progress(&self, files: i64, bytes: i64, skipped: i64, path: &str) {
        self.emit(
            "progress",
            json!({ "files": files, "bytes": bytes, "skipped": skipped, "path": path }),
        );
    }

    pub fn preview_ready<T: Serialize>(
        &self,
        preview_db: &str,
        elapsed: f64,
        stats: &PreviewStats,
        methods: &T,
    ) {
        self.emit(
            "preview_ready",
            json!({
                "preview_db": preview_db,
                "elapsed": elapsed,
                "stats": stats,
                "methods": methods,
            }),
        );
    }
}
