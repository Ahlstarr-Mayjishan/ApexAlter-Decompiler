//! Automatic, supervised reference analysis after workspace publication.
//! The analyzer is trusted application code, embedded in the executable.
use rbxl_script_extractor::{control::CancelToken, process};
use serde::Deserialize;
use std::{
    collections::HashSet,
    ffi::OsString,
    fs::{self, OpenOptions},
    io::{self, BufReader, Read, Write},
    os::windows::fs::MetadataExt,
    path::{Path, PathBuf},
    process::Command,
    time::Duration,
};

const ANALYZER: &[u8] = include_bytes!("../../../scripts/potassium_ref.py");
const LIVE_RECEIVER: &[u8] = include_bytes!("../../../scripts/potassium_live.py");
const ANALYZER_PKG_FILES: &[(&str, &[u8])] = &[
    (
        "potassium_ref_pkg/__init__.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/__init__.py"),
    ),
    (
        "potassium_ref_pkg/privacy.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/privacy.py"),
    ),
    (
        "potassium_ref_pkg/model.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/model.py"),
    ),
    (
        "potassium_ref_pkg/luau_parser.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/luau_parser.py"),
    ),
    (
        "potassium_ref_pkg/knowledge.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/knowledge.py"),
    ),
    (
        "potassium_ref_pkg/resolver.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/resolver.py"),
    ),
    (
        "potassium_ref_pkg/analyzer.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/analyzer.py"),
    ),
    (
        "potassium_ref_pkg/arch_detect.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/arch_detect.py"),
    ),
    (
        "potassium_ref_pkg/packets.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/packets.py"),
    ),
    (
        "potassium_ref_pkg/keybinds.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/keybinds.py"),
    ),
    (
        "potassium_ref_pkg/prompts.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/prompts.py"),
    ),
    (
        "potassium_ref_pkg/animhooks.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/animhooks.py"),
    ),
    (
        "potassium_ref_pkg/anticheat.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/anticheat.py"),
    ),
    (
        "potassium_ref_pkg/semantics.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/semantics.py"),
    ),
    (
        "potassium_ref_pkg/argtypes.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/argtypes.py"),
    ),
    (
        "potassium_ref_pkg/pacing.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/pacing.py"),
    ),
    (
        "potassium_ref_pkg/graph.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/graph.py"),
    ),
    (
        "potassium_ref_pkg/diagrams.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/diagrams.py"),
    ),
    (
        "potassium_ref_pkg/ui_map.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/ui_map.py"),
    ),
    (
        "potassium_ref_pkg/data_schemas.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/data_schemas.py"),
    ),
    (
        "potassium_ref_pkg/live_fusion.py",
        include_bytes!("../../../scripts/live_fusion.py"),
    ),
    (
        "potassium_ref_pkg/surface.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/surface.py"),
    ),
    (
        "potassium_ref_pkg/actions.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/actions.py"),
    ),
    (
        "potassium_ref_pkg/feature_map.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/feature_map.py"),
    ),
    (
        "potassium_ref_pkg/brain_precompute.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/brain_precompute.py"),
    ),
    (
        "potassium_ref_pkg/fast_index.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/fast_index.py"),
    ),
    (
        "potassium_ref_pkg/render.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/render.py"),
    ),
    (
        "potassium_ref_pkg/storage.py",
        include_bytes!("../../../scripts/potassium_ref_pkg/storage.py"),
    ),
];
const QUERY_SERVER: &[u8] = include_bytes!("../../../scripts/potassium_ref_query.py");
const QUERY_PKG_FILES: &[(&str, &[u8])] = &[
    (
        "potassium_ref_query_pkg/__init__.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/__init__.py"),
    ),
    (
        "potassium_ref_query_pkg/graph_ops.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/graph_ops.py"),
    ),
    (
        "potassium_ref_query_pkg/brain_precompute.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/brain_precompute.py"),
    ),
    (
        "potassium_ref_query_pkg/feature_map.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/feature_map.py"),
    ),
    (
        "potassium_ref_query_pkg/diff_engine.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/diff_engine.py"),
    ),
    (
        "potassium_ref_query_pkg/live_fusion.py",
        include_bytes!("../../../scripts/live_fusion.py"),
    ),
    (
        "potassium_ref_query_pkg/index.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/index.py"),
    ),
    (
        "potassium_ref_query_pkg/mcp.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/mcp.py"),
    ),
    (
        "potassium_ref_query_pkg/live_probe.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/live_probe.py"),
    ),
    (
        "potassium_ref_query_pkg/cli.py",
        include_bytes!("../../../scripts/potassium_ref_query_pkg/cli.py"),
    ),
];
const MAX_JSON: u64 = 512 * 1024 * 1024;
const PROBE: &str = "import sys,json; print(json.dumps({'version':list(sys.version_info[:2]),'executable':sys.executable})); sys.exit(0 if sys.version_info >= (3,11) else 1)";

fn materialize_package(root: &Path, files: &[(&str, &[u8])]) -> Result<(), String> {
    for (rel, bytes) in files {
        let dest = root.join(rel);
        if let Some(parent) = dest.parent() {
            fs::create_dir_all(parent).map_err(|error| {
                format!("Cannot create package dir {}: {error}", parent.display())
            })?;
        }
        fs::write(&dest, bytes)
            .map_err(|error| format!("Cannot materialize {}: {error}", dest.display()))?;
    }
    Ok(())
}

#[derive(Clone, Default)]
pub struct Options {
    pub previous: Option<PathBuf>,
    pub watch: Option<PathBuf>,
    pub spy_log: Option<PathBuf>,
}

#[derive(Debug, Deserialize)]
pub struct Ratio {
    pub resolved: usize,
    pub total: usize,
}
impl Ratio {
    pub fn display(&self) -> String {
        if self.total == 0 {
            "N/A".to_owned()
        } else {
            format!("{:.2}%", self.resolved as f64 * 100.0 / self.total as f64)
        }
    }
}
#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Stats {
    pub files: usize,
    pub missing_sources: usize,
    pub partial_or_unsupported_files: usize,
    pub require: Ratio,
    pub remote: Ratio,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Summary {
    format: String,
    format_version: u64,
    analyzer_version: String,
    source_schema_version: u64,
    stats: Stats,
}
#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Schema {
    schema_version: u64,
}
#[derive(Deserialize)]
struct PythonProbe {
    version: [u32; 2],
    executable: PathBuf,
}

pub enum Outcome {
    Ready(Stats),
    Legacy,
}
impl Outcome {
    pub fn status(&self) -> String {
        match self {
            Self::Ready(stats) => format!(
                "Created workspace; links ready (require {}, remote {}). I details / L log.",
                stats.require.display(),
                stats.remote.display()
            ),
            Self::Legacy => {
                "Created legacy workspace; links require a hierarchy-v2 export. I details / L log."
                    .to_owned()
            }
        }
    }
    pub fn details(&self, output: &Path) -> Vec<String> {
        match self {
            Self::Ready(stats) => vec![
                format!("AI Game Brain: {}", output.join("_ref/GAME-BRAIN.md").display()),
                format!("Execution Flows: {}", output.join("_ref/FLOWS.md").display()),
                format!("Remote Protocol: {}", output.join("_ref/PROTOCOL.md").display()),
                format!("Mechanics Index: {}", output.join("_ref/MECHANICS.md").display()),
                format!("Agent MCP Guide: {}", output.join("_ref/AGENT-QUICKSTART.md").display()),
                format!("Source map: {}", output.join("_ref/INDEX.md").display()),
                format!("Changes: {}", output.join("_ref/CHANGES.md").display()),
                format!("Linked require: {}/{} ({})", stats.require.resolved, stats.require.total, stats.require.display()),
                format!("Linked remote/signal sites: {}/{} ({})", stats.remote.resolved, stats.remote.total, stats.remote.display()),
                format!("Readable files: {}; missing sources: {}; partial/unsupported files: {}", stats.files, stats.missing_sources, stats.partial_or_unsupported_files),
                "Static source references; unseen server code and unresolved paths are not guessed.".to_owned(),
            ],
            Self::Legacy => vec!["Source links unavailable for legacy schema 1; the converted workspace is preserved.".to_owned()],
        }
    }
}

struct CheckedReader<R> {
    input: R,
    remaining: u64,
    cancel: CancelToken,
}
impl<R: Read> Read for CheckedReader<R> {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        if self.cancel.is_cancelled() {
            return Err(io::Error::other("Link analysis cancelled"));
        }
        if bytes.is_empty() {
            return Ok(0);
        }
        if self.remaining == 0 {
            return if self.input.read(&mut [0_u8; 1])? == 0 {
                Ok(0)
            } else {
                Err(io::Error::other("Reference metadata exceeds 512 MiB"))
            };
        }
        let limit = (self.remaining as usize).min(bytes.len());
        let count = self.input.read(&mut bytes[..limit])?;
        self.remaining -= count as u64;
        Ok(count)
    }
}

fn json<T: serde::de::DeserializeOwned>(path: &Path, cancel: &CancelToken) -> Result<T, String> {
    cancel.check().map_err(|error| error.to_string())?;
    let metadata =
        fs::symlink_metadata(path).map_err(|error| format!("{}: {error}", path.display()))?;
    if !metadata.is_file() || metadata.file_attributes() & 0x400 != 0 || metadata.len() > MAX_JSON {
        return Err(format!(
            "Reference metadata must be a regular file within 512 MiB: {}",
            path.display()
        ));
    }
    let input = fs::File::open(path).map_err(|error| error.to_string())?;
    let result = serde_json::from_reader(BufReader::new(CheckedReader {
        input,
        remaining: MAX_JSON,
        cancel: cancel.clone(),
    }))
    .map_err(|error| format!("Invalid reference metadata: {error}"));
    cancel.check().map_err(|error| error.to_string())?;
    result
}

fn candidates(
    application: &Path,
    search: Option<OsString>,
    windows: Option<OsString>,
) -> Vec<PathBuf> {
    let mut paths = vec![
        application.join("runtime/python.exe"),
        application.join("python/python.exe"),
    ];
    let directories: Vec<_> = search
        .map(|path| std::env::split_paths(&path).collect())
        .unwrap_or_default();
    // Never ask cmd/PowerShell to interpret a path, or search the export's current directory.
    for name in ["python.exe", "python3.exe", "py.exe"] {
        paths.extend(
            directories
                .iter()
                .filter(|path: &&PathBuf| path.is_absolute())
                .map(|path| path.join(name)),
        );
    }
    // Explorer can retain an old PATH even when the standard launcher is installed.
    if let Some(windows) = windows.map(PathBuf::from).filter(|path| path.is_absolute()) {
        paths.push(windows.join("py.exe"));
    }
    let mut seen = HashSet::new();
    paths
        .into_iter()
        .filter_map(|path| {
            // Uninstalled App Execution Aliases can open the Store. Do not invoke those.
            if path
                .to_string_lossy()
                .to_lowercase()
                .contains("\\microsoft\\windowsapps\\")
            {
                return None;
            }
            let path = path.canonicalize().ok()?;
            let key = path.to_string_lossy().to_lowercase();
            (path.is_file() && seen.insert(key)).then_some(path)
        })
        .collect()
}

fn interpreter(application: &Path, logs: &Path, cancel: &CancelToken) -> Result<PathBuf, String> {
    for (index, path) in candidates(
        application,
        std::env::var_os("PATH"),
        std::env::var_os("SystemRoot"),
    )
    .into_iter()
    .enumerate()
    {
        cancel.check().map_err(|error| error.to_string())?;
        let mut command = Command::new(&path);
        if path
            .file_stem()
            .is_some_and(|name| name.to_string_lossy().eq_ignore_ascii_case("py"))
        {
            command.arg("-3");
        }
        command
            .args(["-I", "-S", "-B", "-c", PROBE])
            .current_dir(logs);
        let output = match process::run(
            &mut command,
            cancel,
            Duration::from_secs(5),
            logs,
            &format!("python-probe-{index}"),
        ) {
            Ok(output) => output,
            Err(error) if cancel.is_cancelled() => return Err(error.to_string()),
            Err(_) => continue,
        };
        if !output.status.success() {
            continue;
        }
        let Ok(probe) = serde_json::from_slice::<PythonProbe>(&output.stdout) else {
            continue;
        };
        if probe.version >= [3, 11] && probe.executable.is_absolute() && probe.executable.is_file()
        {
            return probe
                .executable
                .canonicalize()
                .map_err(|error| error.to_string());
        }
    }
    Err("Python 3.11+ was not found. The workspace is saved; install Python or place its portable runtime in this app's runtime folder, then retry.".to_owned())
}

pub fn analyze(
    output: &Path,
    application: &Path,
    logs: &Path,
    options: &Options,
    cancel: &CancelToken,
) -> Result<Outcome, String> {
    let output = output.canonicalize().map_err(|error| error.to_string())?;
    let schema: Schema = json(&output.join("studio-import-manifest.json"), cancel)?;
    if schema.schema_version == 1 {
        return Ok(Outcome::Legacy);
    }
    if schema.schema_version != 2 {
        return Err("Unsupported workspace schema for source links".to_owned());
    }
    let python = interpreter(application, logs, cancel)?;
    materialize_package(logs, ANALYZER_PKG_FILES)?;
    let script = logs.join("reference-analyzer.py");
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&script)
        .map_err(|error| format!("Cannot prepare built-in link analyzer: {error}"))?;
    file.write_all(ANALYZER)
        .map_err(|error| error.to_string())?;
    file.flush().map_err(|error| error.to_string())?;
    drop(file);
    let mut command = Command::new(python);
    command
        .args(["-I", "-S", "-B"])
        .arg(&script)
        .arg(&output)
        .current_dir(logs);
    if let Some(previous) = &options.previous {
        let previous = std::path::absolute(previous).map_err(|error| error.to_string())?;
        command.arg("--previous").arg(previous);
    }
    if let Some(watch) = &options.watch {
        let watch = std::path::absolute(watch).map_err(|error| error.to_string())?;
        command.arg("--watch").arg(watch);
    }
    if let Some(spy_log) = &options.spy_log {
        let spy_log = std::path::absolute(spy_log).map_err(|error| error.to_string())?;
        command.arg("--spy-log").arg(spy_log);
    }
    let current_exe = std::env::current_exe().ok();
    if let Some(exe) = &current_exe {
        let clean_exe = crate::mcp_setup::normalize_portable_path(exe);
        command.arg("--tui-exe").arg(clean_exe);
    }
    let result = process::run(
        &mut command,
        cancel,
        Duration::from_secs(300),
        logs,
        "reference-analysis",
    )
    .map_err(|error| error.to_string())?;
    if !result.status.success() {
        let detail = String::from_utf8_lossy(&result.stderr);
        let message = detail
            .lines()
            .rev()
            .find(|line| !line.trim().is_empty())
            .unwrap_or("Source link analysis did not finish; see the full log.");
        return Err(message
            .chars()
            .filter(|char| !char.is_control())
            .take(400)
            .collect());
    }
    let summary: Summary = json(&output.join("_ref/graph.json"), cancel)?;
    if summary.format != "potassium-reference"
        || summary.format_version != 1
        || summary.analyzer_version != "1.0.0"
        || summary.source_schema_version != 2
        || summary.stats.require.resolved > summary.stats.require.total
        || summary.stats.remote.resolved > summary.stats.remote.total
        || !output.join("_ref/INDEX.md").is_file()
        || !output.join("_ref/CHANGES.md").is_file()
        || !output.join("_ref/hashes.json").is_file()
        || !output.join("_ref/.generation.json").is_file()
    {
        return Err(
            "Source link analyzer did not publish a complete supported snapshot".to_owned(),
        );
    }
    // Auto-provision universal MCP configs (.mcp.json, .cursor/mcp.json, .vscode/mcp.json,
    // .roo/mcp.json, AGENTS.md, CLAUDE.md) for all major AI coding agents.
    let _ = crate::mcp_setup::provision_workspace_mcp(&output, current_exe.as_deref());
    Ok(Outcome::Ready(summary.stats))
}

fn query_runner_cache_root() -> PathBuf {
    std::env::var_os("LOCALAPPDATA")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(std::env::temp_dir)
        .join("PotassiumRojoTUI")
        .join("query-runner")
}

fn fnv1a_update(mut hash: u64, bytes: &[u8]) -> u64 {
    for &b in bytes {
        hash ^= b as u64;
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    hash
}

fn query_bundle_hash() -> String {
    let mut h = 0xcbf2_9ce4_8422_2325_u64;
    h = fnv1a_update(h, QUERY_SERVER);
    for (rel, bytes) in QUERY_PKG_FILES {
        h = fnv1a_update(h, rel.as_bytes());
        h = fnv1a_update(h, bytes);
    }
    format!("{h:016x}")
}

fn ensure_cached_query_runner() -> Result<PathBuf, String> {
    let dir = query_runner_cache_root().join(query_bundle_hash());
    let ready = dir.join(".ready");
    let script = dir.join("potassium_ref_query.py");
    if ready.is_file() && script.is_file() {
        return Ok(script);
    }
    fs::create_dir_all(&dir).map_err(|e| format!("Cannot create query cache dir: {e}"))?;
    materialize_package(&dir, QUERY_PKG_FILES)?;
    fs::write(&script, QUERY_SERVER).map_err(|e| format!("Cannot write query server: {e}"))?;
    let _ = fs::write(&ready, b"ok");
    Ok(script)
}

fn resolve_fast_python(app_dir: &Path, cancel: &CancelToken) -> Result<PathBuf, String> {
    let cache_root = query_runner_cache_root();
    let py_cache = cache_root.join("python-path.txt");
    if let Ok(saved) = fs::read_to_string(&py_cache) {
        let p = PathBuf::from(saved.trim());
        if p.is_absolute() && p.is_file() {
            return Ok(p);
        }
    }
    let probe_stage =
        std::env::temp_dir().join(format!("potassium-py-probe-{}", std::process::id()));
    let _ = fs::create_dir_all(&probe_stage);
    let found = interpreter(app_dir, &probe_stage, cancel);
    let _ = fs::remove_dir_all(&probe_stage);
    let exe = found?;
    let _ = fs::create_dir_all(&cache_root);
    let _ = fs::write(&py_cache, exe.to_string_lossy().as_bytes());
    Ok(exe)
}

pub fn run_query_or_mcp(
    mode: &str,
    workspace: &Path,
    extra_args: &[OsString],
) -> Result<i32, String> {
    let app_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."));
    let cancel = CancelToken::default();
    let python = resolve_fast_python(&app_dir, &cancel)?;
    let script = ensure_cached_query_runner()?;
    let mut cmd = Command::new(python);
    cmd.args(["-I", "-S", "-B"])
        .arg(&script)
        .arg(mode)
        .arg(workspace);
    for arg in extra_args {
        cmd.arg(arg);
    }
    let status = cmd
        .status()
        .map_err(|e| format!("Failed to start reference query/MCP engine: {e}"))?;
    Ok(status.code().unwrap_or(1))
}

pub fn run_reindex(workspace: &Path, options: &Options) -> Result<Outcome, String> {
    let app_dir = std::env::current_exe()
        .ok()
        .and_then(|p| p.parent().map(Path::to_path_buf))
        .unwrap_or_else(|| PathBuf::from("."));
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let stage =
        std::env::temp_dir().join(format!("potassium-reindex-{}-{nanos}", std::process::id()));
    fs::create_dir_all(&stage).map_err(|e| format!("Cannot create staging dir: {e}"))?;
    let cancel = CancelToken::default();
    let result = analyze(workspace, &app_dir, &stage, options, &cancel);
    let _ = fs::remove_dir_all(&stage);
    result
}

pub fn incomplete(cancelled: bool) -> String {
    if cancelled {
        "Created workspace; link analysis cancelled. Exported files are preserved. I details / L log.".to_owned()
    } else {
        "Created workspace; links incomplete. Exported files are preserved. I details / L log."
            .to_owned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn partial_link_work_does_not_claim_export_was_removed() {
        assert!(incomplete(true).contains("preserved"));
        assert!(incomplete(false).contains("links incomplete"));
        assert!(!incomplete(true).contains("not published"));
    }

    #[test]
    fn ratio_has_no_false_hundred_percent_for_an_empty_set() {
        assert_eq!(
            Ratio {
                resolved: 0,
                total: 0
            }
            .display(),
            "N/A"
        );
        assert_eq!(
            Ratio {
                resolved: 3,
                total: 4
            }
            .display(),
            "75.00%"
        );
    }

    #[test]
    fn metadata_reads_stop_when_cancelled_and_when_over_budget() {
        let cancel = CancelToken::default();
        let mut reader = CheckedReader {
            input: &b"abcd"[..],
            remaining: 3,
            cancel: cancel.clone(),
        };
        let mut bytes = Vec::new();
        assert!(reader.read_to_end(&mut bytes).is_err());
        cancel.cancel();
        let mut reader = CheckedReader {
            input: &b"abc"[..],
            remaining: 10,
            cancel,
        };
        assert!(reader.read_to_end(&mut Vec::new()).is_err());
    }

    #[test]
    fn embedded_analyzer_is_the_supported_program() {
        let source = std::str::from_utf8(ANALYZER).unwrap();
        assert!(source.contains("VERSION = \"1.0.0\""));
        assert!(source.contains("sys.dont_write_bytecode = True"));
        let query_source = std::str::from_utf8(QUERY_SERVER).unwrap();
        assert!(query_source.contains("MCP_PROTOCOL_VERSION"));
        assert!(query_source.contains("sys.dont_write_bytecode = True"));
    }

    #[test]
    fn discovery_never_searches_relative_current_directory() {
        let directory =
            std::env::temp_dir().join(format!("reference-discovery-{}", std::process::id()));
        fs::create_dir(&directory).unwrap();
        let runtime = directory.join("runtime");
        fs::create_dir(&runtime).unwrap();
        let file = runtime.join("python.exe");
        fs::write(&file, b"fixture, never executed").unwrap();
        let result = candidates(&directory, Some(OsString::from(".;relative;")), None);
        assert_eq!(result, vec![file.canonicalize().unwrap()]);
        fs::remove_file(file).unwrap();
        fs::remove_dir(runtime).unwrap();
        fs::remove_dir(directory).unwrap();
    }

    #[test]
    fn installed_launcher_is_found_when_path_is_empty() {
        let directory =
            std::env::temp_dir().join(format!("reference-system-launcher-{}", std::process::id()));
        fs::create_dir(&directory).unwrap();
        let launcher = directory.join("py.exe");
        fs::write(&launcher, b"fixture, never executed").unwrap();
        assert_eq!(
            candidates(
                &directory,
                Some(OsString::new()),
                Some(directory.clone().into_os_string())
            ),
            vec![launcher.canonicalize().unwrap()]
        );
        fs::remove_file(launcher).unwrap();
        fs::remove_dir(directory).unwrap();
    }
}

/// A running live-mode receiver (`potassium_live.py`). Dropping it stops the receiver.
pub struct LiveSession {
    child: std::process::Child,
    pub out: PathBuf,
}

impl LiveSession {
    /// `Some(exit status text)` once the receiver has exited.
    pub fn exited(&mut self) -> Option<String> {
        match self.child.try_wait() {
            Ok(Some(status)) => Some(status.to_string()),
            Ok(None) => None,
            Err(error) => Some(error.to_string()),
        }
    }
}

impl Drop for LiveSession {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Output folder for a live source folder, kept beside it so one live game maps to one output.
pub fn live_output_for(folder: &Path) -> PathBuf {
    let name = folder
        .file_name()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_else(|| "live".to_owned());
    folder.with_file_name(format!("{name}-live-out"))
}

pub fn start_live(
    folder: &Path,
    application: &Path,
    logs: &Path,
    cancel: &CancelToken,
) -> Result<LiveSession, String> {
    use std::os::windows::process::CommandExt;
    let python = interpreter(application, logs, cancel)?;
    fs::create_dir_all(logs).map_err(|error| error.to_string())?;
    let script = logs.join("potassium_live.py");
    fs::write(&script, LIVE_RECEIVER)
        .map_err(|error| format!("Cannot prepare live receiver: {error}"))?;
    let out = live_output_for(folder);
    let log =
        fs::File::create(logs.join("live-receiver.log")).map_err(|error| error.to_string())?;
    let log_err = log.try_clone().map_err(|error| error.to_string())?;
    let exe = std::env::current_exe().map_err(|error| error.to_string())?;
    let child = Command::new(python)
        .args(["-I", "-S", "-B"])
        .arg(&script)
        .arg(folder)
        .arg("--out")
        .arg(&out)
        .arg("--exe")
        .arg(crate::mcp_setup::normalize_portable_path(&exe))
        .args(["--ws-port", "47831"])
        .current_dir(logs)
        .stdin(std::process::Stdio::null())
        .stdout(log)
        .stderr(log_err)
        .creation_flags(0x0800_0000)
        .spawn()
        .map_err(|error| format!("Cannot start live receiver: {error}"))?;
    Ok(LiveSession { child, out })
}

/// One-line summary from `live-status.json`, or `None` before the first generation exists.
pub fn live_status(out: &Path) -> Option<String> {
    let value: serde_json::Value =
        serde_json::from_slice(&fs::read(out.join("live-status.json")).ok()?).ok()?;
    Some(format!(
        "generation {} - {} scripts, {} remotes - {}",
        value.get("generation")?.as_u64()?,
        value.get("scripts")?.as_u64()?,
        value.get("remotes")?.as_u64()?,
        value.get("workspace")?.as_str()?
    ))
}

#[cfg(test)]
mod live_tests {
    use super::*;

    #[test]
    fn live_output_sits_beside_source_folder() {
        let out = live_output_for(Path::new(r"C:\ws\AHL LiveS-456"));
        assert_eq!(out, PathBuf::from(r"C:\ws\AHL LiveS-456-live-out"));
    }

    #[test]
    fn live_status_summarises_generation_file() {
        let dir = std::env::temp_dir().join(format!("live-status-test-{}", std::process::id()));
        fs::create_dir_all(&dir).unwrap();
        assert_eq!(live_status(&dir), None);
        fs::write(
            dir.join("live-status.json"),
            br#"{"generation":2,"remotes":5,"scripts":9,"workspace":"gen-000002"}"#,
        )
        .unwrap();
        assert_eq!(
            live_status(&dir).as_deref(),
            Some("generation 2 - 9 scripts, 5 remotes - gen-000002")
        );
        fs::remove_dir_all(&dir).unwrap();
    }
}
