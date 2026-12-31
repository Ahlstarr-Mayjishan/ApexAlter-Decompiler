//! Tovek configuration, discovery, cache paths, job/summary types, and utility helpers.

use crate::Result;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    env, fs,
    path::{Path, PathBuf},
    sync::Arc,
    time::{SystemTime, UNIX_EPOCH},
};

pub(crate) const MIN_LUAU_BYTECODE_VERSION: u8 = 3;
pub(crate) const MAX_LUAU_BYTECODE_VERSION: u8 = 14;
pub(crate) const MAX_SINGLE_BYTECODE_BYTES: u64 = 64 * 1024 * 1024;

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FallbackDecompiler {
    pub name: String,
    pub path: PathBuf,
    #[serde(default)]
    pub args: Vec<String>,
    #[serde(default = "default_timeout_secs")]
    pub timeout_secs: u64,
}

fn default_timeout_secs() -> u64 {
    60
}

#[derive(Debug, Clone, Default, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TovekConfig {
    #[serde(default)]
    pub tovek_path: Option<PathBuf>,
    #[serde(default)]
    pub tovek_args: Option<Vec<String>>,
    #[serde(default)]
    pub tovek_auto_update: Option<bool>,
    #[serde(default)]
    pub tovek_style: Option<String>,
    #[serde(default)]
    pub tovek_assume_standard_libraries: Option<bool>,
    #[serde(default)]
    pub tovek_assume_no_nan: Option<bool>,
    #[serde(default)]
    pub tovek_synthesize_arithmetic_loops: Option<bool>,
    #[serde(default)]
    pub tovek_dont_reuse_var: Option<bool>,
    #[serde(default)]
    pub tovek_emit_upvalue_analysis: Option<bool>,
    #[serde(default)]
    pub tovek_disasm_fallback: Option<bool>,
    #[serde(default)]
    pub tovek_cache_dir: Option<PathBuf>,
    #[serde(default)]
    pub fallback_decompilers: Vec<FallbackDecompiler>,
    /// `Fission.Batch` (SecondNewtonLaw/Fission). Runs before Tovek when present.
    #[serde(default)]
    pub fission_path: Option<PathBuf>,
    /// `false` turns the Fission pass off even when `Fission.Batch` is found.
    #[serde(default)]
    pub fission_enabled: Option<bool>,
    /// Per-script decompile budget passed to Fission (default 60000 ms).
    #[serde(default)]
    pub fission_budget_ms: Option<u64>,
}

impl TovekConfig {
    /// Automatic Tovek updates are opt-in: they download and run a new
    /// executable from a third-party repository, and the checksum they verify
    /// comes from that same release, so it cannot prove where the file came
    /// from. Enable with `"tovekAutoUpdate": true` or
    /// `POTASSIUM_TOVEK_AUTO_UPDATE=1`; `U` / `--update-tovek` still update on demand.
    pub fn auto_update_enabled(&self) -> bool {
        self.tovek_auto_update.unwrap_or(false)
    }

    pub fn style(&self) -> &str {
        match self.tovek_style.as_deref() {
            Some("compact") => "compact",
            _ => "default",
        }
    }

    pub fn assume_standard_libraries(&self) -> bool {
        self.tovek_assume_standard_libraries.unwrap_or(false)
    }

    pub fn assume_no_nan(&self) -> bool {
        self.tovek_assume_no_nan.unwrap_or(false)
    }

    pub fn synthesize_arithmetic_loops(&self) -> bool {
        self.tovek_synthesize_arithmetic_loops.unwrap_or(false)
    }

    pub fn dont_reuse_var(&self) -> bool {
        self.tovek_dont_reuse_var.unwrap_or(false)
    }

    pub fn emit_upvalue_analysis(&self) -> bool {
        self.tovek_emit_upvalue_analysis.unwrap_or(false)
    }

    pub fn disasm_fallback_enabled(&self) -> bool {
        self.tovek_disasm_fallback.unwrap_or(true)
    }

    pub fn fission_budget_ms(&self) -> u64 {
        self.fission_budget_ms
            .unwrap_or(60_000)
            .clamp(1_000, 600_000)
    }

    /// The Fission executable to run first, if it is on and present.
    pub fn fission_exe(&self) -> Option<&Path> {
        if self.fission_enabled == Some(false) {
            return None;
        }
        self.fission_path.as_deref().filter(|p| p.is_file())
    }
}

#[derive(Debug, Clone)]
pub struct ResolveOptions {
    pub enabled: bool,
    pub allow_auto_update: bool,
    pub application_dir: Option<PathBuf>,
}

impl Default for ResolveOptions {
    fn default() -> Self {
        Self {
            enabled: true,
            allow_auto_update: true,
            application_dir: None,
        }
    }
}

#[derive(Debug, Clone)]
pub struct BytecodeJob {
    pub cache_key: String,
    pub bytecode_path: PathBuf,
    pub roblox_encoded: bool,
}

#[derive(Debug, Clone)]
pub struct ResolvedSource {
    pub bytes: Arc<[u8]>,
    pub decompiler: String,
    pub from_cache: bool,
}

#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TovekCacheStats {
    pub hits: u64,
    pub misses: u64,
    pub executable_sha256: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct TovekSummary {
    pub enabled: bool,
    pub tool_path: Option<String>,
    pub tool_version: Option<String>,
    pub mode: String,
    pub unique_bytecodes: usize,
    pub unpacked_containers: usize,
    pub recovered_strict: usize,
    pub recovered_dispatcher: usize,
    pub recovered_fallback: usize,
    pub recovered_fission: usize,
    pub fission_path: Option<String>,
    pub recovered_disasm: usize,
    pub skipped_invalid_bytecode: usize,
    pub failed: usize,
    pub cache_dir: Option<String>,
    pub cache: TovekCacheStats,
    pub update_note: Option<String>,
}

impl TovekSummary {
    pub fn total_recovered(&self) -> usize {
        self.recovered_strict
            + self.recovered_dispatcher
            + self.recovered_fallback
            + self.recovered_fission
    }

    /// Scripts that only have a disassembly stub (not real decompiled source).
    /// Reported separately so they are never counted as a successful recovery.
    pub fn degraded(&self) -> usize {
        self.recovered_disasm
    }
}

#[derive(Debug, Default)]
pub struct ResolveOutcome {
    pub sources: HashMap<String, ResolvedSource>,
    pub errors: HashMap<String, String>,
    pub summary: TovekSummary,
}

pub fn load_config(application: Option<&Path>, export_root: Option<&Path>) -> TovekConfig {
    let mut config = TovekConfig::default();
    let mut candidates = Vec::new();
    if let Some(root) = export_root {
        candidates.push(root.join("potassium-rojo-tui.json"));
        if let Some(parent) = root.parent() {
            candidates.push(parent.join("potassium-rojo-tui.json"));
        }
    }
    if let Some(app) = application {
        candidates.push(app.join("potassium-rojo-tui.json"));
    }
    if let Ok(cwd) = env::current_dir() {
        candidates.push(cwd.join("potassium-rojo-tui.json"));
    }

    // Earlier candidates win (export-local overrides application/cwd).
    for path in candidates {
        if let Ok(bytes) = fs::read(&path)
            && let Ok(parsed) = serde_json::from_slice::<TovekConfig>(&bytes)
        {
            if config.tovek_path.is_none()
                && let Some(p) = parsed.tovek_path
                && !p.as_os_str().is_empty()
            {
                config.tovek_path = Some(p);
            }
            if config.tovek_args.is_none() && parsed.tovek_args.is_some() {
                config.tovek_args = parsed.tovek_args;
            }
            if config.tovek_auto_update.is_none() && parsed.tovek_auto_update.is_some() {
                config.tovek_auto_update = parsed.tovek_auto_update;
            }
            if config.tovek_style.is_none() && parsed.tovek_style.is_some() {
                config.tovek_style = parsed.tovek_style;
            }
            if config.tovek_assume_standard_libraries.is_none()
                && parsed.tovek_assume_standard_libraries.is_some()
            {
                config.tovek_assume_standard_libraries = parsed.tovek_assume_standard_libraries;
            }
            if config.tovek_assume_no_nan.is_none() && parsed.tovek_assume_no_nan.is_some() {
                config.tovek_assume_no_nan = parsed.tovek_assume_no_nan;
            }
            if config.tovek_synthesize_arithmetic_loops.is_none()
                && parsed.tovek_synthesize_arithmetic_loops.is_some()
            {
                config.tovek_synthesize_arithmetic_loops = parsed.tovek_synthesize_arithmetic_loops;
            }
            if config.tovek_dont_reuse_var.is_none() && parsed.tovek_dont_reuse_var.is_some() {
                config.tovek_dont_reuse_var = parsed.tovek_dont_reuse_var;
            }
            if config.tovek_emit_upvalue_analysis.is_none()
                && parsed.tovek_emit_upvalue_analysis.is_some()
            {
                config.tovek_emit_upvalue_analysis = parsed.tovek_emit_upvalue_analysis;
            }
            if config.tovek_disasm_fallback.is_none() && parsed.tovek_disasm_fallback.is_some() {
                config.tovek_disasm_fallback = parsed.tovek_disasm_fallback;
            }
            if config.tovek_cache_dir.is_none()
                && let Some(dir) = parsed.tovek_cache_dir
                && !dir.as_os_str().is_empty()
            {
                config.tovek_cache_dir = Some(dir);
            }
            if config.fallback_decompilers.is_empty() && !parsed.fallback_decompilers.is_empty() {
                config.fallback_decompilers = parsed.fallback_decompilers;
            }
            if config.fission_path.is_none()
                && let Some(p) = parsed.fission_path
                && !p.as_os_str().is_empty()
            {
                config.fission_path = Some(p);
            }
            if config.fission_enabled.is_none() && parsed.fission_enabled.is_some() {
                config.fission_enabled = parsed.fission_enabled;
            }
            if config.fission_budget_ms.is_none() && parsed.fission_budget_ms.is_some() {
                config.fission_budget_ms = parsed.fission_budget_ms;
            }
        }
    }

    // Environment variable overrides config file.
    if let Ok(path) = env::var("POTASSIUM_TOVEK") {
        let trimmed = path.trim();
        if !trimmed.is_empty() {
            config.tovek_path = Some(PathBuf::from(trimmed));
        }
    }
    if let Some(on) = auto_update_env_override() {
        config.tovek_auto_update = Some(on);
    }
    if let Ok(flag) = env::var("POTASSIUM_TOVEK_DISASM_FALLBACK") {
        let lower = flag.trim().to_ascii_lowercase();
        if matches!(lower.as_str(), "0" | "false" | "no" | "off") {
            config.tovek_disasm_fallback = Some(false);
        } else if matches!(lower.as_str(), "1" | "true" | "yes" | "on") {
            config.tovek_disasm_fallback = Some(true);
        }
    }

    // Auto-discover managed installation or PATH if not explicitly configured.
    if config
        .tovek_path
        .as_ref()
        .is_none_or(|p| p.as_os_str().is_empty() || !p.is_file())
    {
        if let Some(managed) = find_managed_tovek(application) {
            config.tovek_path = Some(managed);
        } else if let Some(in_path) = find_in_path(&["luau-lifter.exe", "tovek.cmd", "tovek.exe"]) {
            config.tovek_path = Some(in_path);
        }
    }

    // POTASSIUM_FISSION is a path to Fission.Batch, or off/0 to skip the Fission pass.
    if let Ok(value) = env::var("POTASSIUM_FISSION") {
        let trimmed = value.trim();
        if parse_on_off(trimmed) == Some(false) {
            config.fission_enabled = Some(false);
        } else if !trimmed.is_empty() && parse_on_off(trimmed).is_none() {
            config.fission_path = Some(PathBuf::from(trimmed));
        }
    }
    if config
        .fission_path
        .as_ref()
        .is_none_or(|p| p.as_os_str().is_empty() || !p.is_file())
    {
        config.fission_path = find_fission(application)
            .or_else(|| find_in_path(&["Fission.Batch.exe", "Fission.Batch"]));
    }

    if config.tovek_args.is_none() {
        config.tovek_args = Some(vec!["-e".to_owned()]);
    }
    config
}

/// `Fission.Batch.exe` (with its `Fission.Batch.Worker.exe`) under `tools/fission`
/// next to the application or in the managed tools folder.
fn find_fission(application: Option<&Path>) -> Option<PathBuf> {
    let mut roots = Vec::new();
    if let Some(app) = application {
        roots.push(app.join("tools").join("fission"));
    }
    if let Some(parent) = managed_install_root(application).parent() {
        roots.push(parent.join("fission"));
    }
    roots
        .into_iter()
        .map(|dir| dir.join("Fission.Batch.exe"))
        .find(|exe| exe.is_file())
}

/// `POTASSIUM_TOVEK_AUTO_UPDATE` read as an explicit on/off switch; `None` when
/// it is unset or not a recognised value. Shared by `load_config` and the TUI so
/// both agree on whether automatic updates are enabled.
pub fn auto_update_env_override() -> Option<bool> {
    env::var("POTASSIUM_TOVEK_AUTO_UPDATE")
        .ok()
        .and_then(|flag| parse_on_off(&flag))
}

pub(crate) fn parse_on_off(flag: &str) -> Option<bool> {
    match flag.trim().to_ascii_lowercase().as_str() {
        "0" | "false" | "no" | "off" => Some(false),
        "1" | "true" | "yes" | "on" => Some(true),
        _ => None,
    }
}

pub fn default_cache_dir(application: Option<&Path>, config: &TovekConfig) -> PathBuf {
    if let Some(dir) = &config.tovek_cache_dir
        && !dir.as_os_str().is_empty()
    {
        return dir.clone();
    }
    if let Ok(dir) = env::var("POTASSIUM_TOVEK_CACHE") {
        let trimmed = dir.trim();
        if !trimmed.is_empty() {
            return PathBuf::from(trimmed);
        }
    }
    if let Ok(local_app) = env::var("LOCALAPPDATA")
        && !local_app.trim().is_empty()
    {
        return PathBuf::from(local_app)
            .join("PotassiumRojoTUI")
            .join("tovek-cache");
    }
    if let Some(app) = application {
        return app.join(".tovek-cache");
    }
    env::temp_dir().join("potassium-rojo-tovek-cache")
}

pub fn managed_install_root(application: Option<&Path>) -> PathBuf {
    if let Ok(root) = env::var("POTASSIUM_TOVEK_INSTALL_DIR")
        && !root.trim().is_empty()
    {
        return PathBuf::from(root);
    }
    if let Ok(local_app) = env::var("LOCALAPPDATA")
        && !local_app.trim().is_empty()
    {
        return PathBuf::from(local_app)
            .join("PotassiumRojoTUI")
            .join("tools")
            .join("tovek");
    }
    if let Some(app) = application {
        return app.join("tools").join("tovek");
    }
    env::temp_dir().join("potassium-rojo-tovek")
}

fn find_managed_tovek(application: Option<&Path>) -> Option<PathBuf> {
    let mut roots = Vec::new();
    if let Some(app) = application {
        roots.push(app.join("tools").join("tovek").join("current"));
    }
    roots.push(managed_install_root(application).join("current"));
    for dir in roots {
        let exe = dir.join("luau-lifter.exe");
        if exe.is_file() {
            return Some(exe);
        }
    }
    None
}

fn find_in_path(names: &[&str]) -> Option<PathBuf> {
    let path_var = env::var_os("PATH")?;
    for dir in env::split_paths(&path_var) {
        for name in names {
            let candidate = dir.join(name);
            if candidate.is_file() {
                return Some(candidate);
            }
        }
    }
    None
}

/// Validates that raw bytes look like a Luau bytecode blob (versions v3..=v14).
pub fn validate_bytecode_header(bytes: &[u8]) -> std::result::Result<u8, &'static str> {
    let Some(&version) = bytes.first() else {
        return Err("Empty bytecode payload");
    };
    if !(MIN_LUAU_BYTECODE_VERSION..=MAX_LUAU_BYTECODE_VERSION).contains(&version) {
        return Err("Unsupported or invalid Luau bytecode version header");
    }
    if bytes.len() < 4 {
        return Err("Truncated Luau bytecode payload");
    }
    Ok(version)
}

/// Standard RFC 4648 base64 encoding without extra crate dependencies.
pub fn encode_base64(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    let mut chunks = input.chunks_exact(3);
    for chunk in &mut chunks {
        let n = ((chunk[0] as u32) << 16) | ((chunk[1] as u32) << 8) | (chunk[2] as u32);
        out.push(TABLE[((n >> 18) & 0x3f) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3f) as usize] as char);
        out.push(TABLE[((n >> 6) & 0x3f) as usize] as char);
        out.push(TABLE[(n & 0x3f) as usize] as char);
    }
    let rem = chunks.remainder();
    match rem.len() {
        1 => {
            let n = (rem[0] as u32) << 16;
            out.push(TABLE[((n >> 18) & 0x3f) as usize] as char);
            out.push(TABLE[((n >> 12) & 0x3f) as usize] as char);
            out.push('=');
            out.push('=');
        }
        2 => {
            let n = ((rem[0] as u32) << 16) | ((rem[1] as u32) << 8);
            out.push(TABLE[((n >> 18) & 0x3f) as usize] as char);
            out.push(TABLE[((n >> 12) & 0x3f) as usize] as char);
            out.push(TABLE[((n >> 6) & 0x3f) as usize] as char);
            out.push('=');
        }
        _ => {}
    }
    out
}

pub(crate) struct ValidatedJob {
    pub(crate) cache_key: String,
    pub(crate) bytes: Vec<u8>,
    pub(crate) decode_key: u16,
    pub(crate) container: crate::bytecode::BytecodeContainer,
}

pub(crate) fn tool_cache_bucket(exe: &Path, args: &[String]) -> String {
    let mut hasher: u64 = 0xcbf29ce484222325;
    let mut feed = |bytes: &[u8]| {
        for &b in bytes {
            hasher ^= b as u64;
            hasher = hasher.wrapping_mul(0x100000001b3);
        }
    };
    feed(exe.to_string_lossy().as_bytes());
    if let Ok(meta) = fs::metadata(exe) {
        feed(&meta.len().to_le_bytes());
        if let Ok(modified) = meta.modified()
            && let Ok(dur) = modified.duration_since(UNIX_EPOCH)
        {
            feed(&dur.as_secs().to_le_bytes());
        }
    }
    for arg in args {
        feed(b"\0");
        feed(arg.as_bytes());
    }
    format!("b{hasher:016x}")
}

pub(crate) fn sanitize_stem(value: &str) -> String {
    let cleaned: String = value
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .take(48)
        .collect();
    if cleaned.is_empty() {
        "item".to_owned()
    } else {
        cleaned
    }
}

pub(crate) fn make_temp_dir(prefix: &str) -> Result<PathBuf> {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let path = env::temp_dir().join(format!("potassium-{prefix}-{}-{nanos}", std::process::id()));
    fs::create_dir_all(&path)?;
    Ok(path)
}

pub(crate) fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

pub(crate) struct TempDirGuard(pub(crate) PathBuf);
impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn summary_json(summary: &TovekSummary) -> Value {
    json!(summary)
}
