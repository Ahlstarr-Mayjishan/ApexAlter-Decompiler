//! Native decompile export folders (`manifest.partial.jsonl`) -> hierarchy-v2 workspaces,
//! powered by the unified immutable offline Tovek pipeline.

use crate::control::CancelToken;
use crate::tovek::{self, BytecodeJob, ResolveOptions};
use crate::{Node, Result, write_hierarchy_with_cancel};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    fs::{self, File},
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    sync::Arc,
};

pub use crate::tovek::{TovekConfig, load_config as load_tovek_config};

#[derive(Debug, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
struct ScriptRecord {
    #[serde(default)]
    name: String,
    class_name: String,
    #[serde(default)]
    roblox_path: String,
    #[serde(default)]
    path_segments: Vec<String>,
    #[serde(default)]
    bytecode_hash: Option<String>,
    #[serde(default)]
    source_file: Option<String>,
    #[serde(default)]
    bytecode_file: Option<String>,
    #[serde(default)]
    bytecode_roblox_encoded: Option<bool>,
    #[serde(default)]
    decompiler: Option<String>,
    status: String,
    #[serde(default)]
    error: Option<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct RemoteRecord {
    name: String,
    class_name: String,
    #[serde(default)]
    roblox_path: String,
    #[serde(default)]
    path_segments: Vec<String>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct ManifestMeta {
    #[serde(default)]
    place_id: Option<u64>,
    #[serde(default)]
    format: Option<String>,
    #[serde(default)]
    schema_version: Option<u64>,
}

/// True when `path` is a native export root (or a marker file inside one).
pub fn is_native_export(path: &Path) -> bool {
    resolve_root(path).is_some()
}

pub fn resolve_root(path: &Path) -> Option<PathBuf> {
    if path.is_dir() && looks_like_root(path) {
        return Some(path.to_path_buf());
    }
    if path.is_file() {
        let name = path.file_name()?.to_string_lossy();
        if matches!(
            name.as_ref(),
            "manifest.partial.jsonl" | "manifest.json" | "summary.json" | "remotes.json"
        ) {
            let parent = path.parent()?;
            if looks_like_root(parent) {
                return Some(parent.to_path_buf());
            }
        }
    }
    None
}

fn looks_like_root(path: &Path) -> bool {
    // Require the jsonl stream or an explicit native format marker.
    path.join("manifest.partial.jsonl").is_file()
        || (path.join("manifest.json").is_file() && meta_says_native(&path.join("manifest.json")))
}

fn meta_says_native(manifest: &Path) -> bool {
    let Ok(file) = File::open(manifest) else {
        return false;
    };
    let Ok(meta) = serde_json::from_reader::<_, ManifestMeta>(BufReader::new(file)) else {
        return false;
    };
    meta.format
        .as_deref()
        .is_some_and(|f| f == "potassium-native-export")
        || (meta.schema_version == Some(2)
            && Path::new(manifest)
                .with_file_name("manifest.partial.jsonl")
                .exists())
}

pub fn inspect(path: &Path, cancel: &CancelToken) -> Result<String> {
    let root = resolve_root(path).ok_or("Not a Potassium native export folder")?;
    let scripts = read_scripts(&root, cancel)?;
    let remotes = read_remotes(&root, cancel)?;
    let with_source = scripts
        .iter()
        .filter(|s| {
            matches!(
                s.status.as_str(),
                "decompiled" | "cached" | "duplicate" | "tovek" | "fission"
            )
        })
        .count();
    let failed = scripts.iter().filter(|s| s.status == "failed").count();
    let with_bytecode = scripts
        .iter()
        .filter(|s| s.status == "failed" && s.bytecode_file.is_some())
        .count();
    Ok(format!(
        "Native export: {} scripts ({} with source, {} failed, {} bytecode ready for Tovek), {} remotes at {}",
        scripts.len(),
        with_source,
        failed,
        with_bytecode,
        remotes.len(),
        root.display()
    ))
}

pub fn convert(
    path: &Path,
    output: &Path,
    name: &str,
    cancel: &CancelToken,
    application: Option<&Path>,
) -> Result<String> {
    let options = ResolveOptions {
        enabled: true,
        allow_auto_update: true,
        application_dir: application.map(Path::to_path_buf),
    };
    convert_with_options(path, output, name, cancel, &options, None)
}

pub fn convert_with_options(
    path: &Path,
    output: &Path,
    name: &str,
    cancel: &CancelToken,
    tovek_options: &ResolveOptions,
    mut progress: Option<&mut dyn FnMut(&str)>,
) -> Result<String> {
    let root = resolve_root(path)
        .ok_or("Not a Potassium native export folder")?
        .canonicalize()?;
    if let Some(cb) = progress.as_deref_mut() {
        cb("Reading native export records");
    }
    let mut scripts = read_scripts(&root, cancel)?;
    let remotes = read_remotes(&root, cancel)?;
    let place_id = read_place_id(&root);

    // Collect offline decompile jobs without touching the input directory.
    let mut jobs = Vec::new();
    let mut script_cache_keys: Vec<Option<String>> = Vec::with_capacity(scripts.len());
    for record in &scripts {
        cancel.check()?;
        if record.status == "failed"
            && let Some(relative) = record.bytecode_file.as_ref()
        {
            let bc_path = resolve_under_root(&root, relative)?;
            let cache_key = record
                .bytecode_hash
                .clone()
                .filter(|h| !h.trim().is_empty())
                .unwrap_or_else(|| crate::tovek::content_cache_key(&bc_path));
            jobs.push(BytecodeJob {
                cache_key: cache_key.clone(),
                bytecode_path: bc_path,
                roblox_encoded: record.bytecode_roblox_encoded.unwrap_or(true),
            });
            script_cache_keys.push(Some(cache_key));
        } else {
            script_cache_keys.push(None);
        }
    }

    let resolved = tovek::resolve_sources(
        &jobs,
        Some(&root),
        tovek_options,
        cancel,
        progress
            .as_mut()
            .map(|cb| &mut **cb as &mut dyn FnMut(&str)),
    )?;

    let mut filled = 0usize;
    let mut tovek_sources: HashMap<usize, Arc<[u8]>> = HashMap::new();
    for (idx, record) in scripts.iter_mut().enumerate() {
        if let Some(cache_key) = &script_cache_keys[idx] {
            if let Some(src) = resolved.sources.get(cache_key) {
                tovek_sources.insert(idx, src.bytes.clone());
                record.status = src.decompiler.clone();
                record.decompiler = Some(src.decompiler.clone());
                record.error = None;
                filled += 1;
            } else if let Some(err) = resolved.errors.get(cache_key) {
                let prev = record.error.as_deref().unwrap_or("");
                record.error = Some(if prev.is_empty() {
                    format!("Offline decompile: {err}")
                } else {
                    format!("{prev} | offline decompile: {err}")
                });
            }
        }
    }

    if let Some(cb) = progress {
        cb("Writing script and remote workspace");
    }
    let (nodes, sources, recovery) =
        build_hierarchy(&root, &scripts, &tovek_sources, &remotes, cancel)?;
    write_hierarchy_with_cancel(
        &nodes,
        &sources,
        &HashMap::new(),
        output,
        name,
        json!({
            "placeId": place_id,
            "format": "potassium-native-export",
            "formatVersion": 1,
            "note": "Built from Potassium Native Exporter (jsonl) without modifying input files. Missing sources are empty placeholders. Exported script Disabled/RunContext are not present in this legacy path.",
            "tovekFilled": filled,
            "tovek": tovek::summary_json(&resolved.summary),
            "sourceRecovery": recovery,
        }),
        cancel,
    )?;
    Ok(format!(
        "Created hierarchy project from native export: {} nodes, {} sources (Tovek recovered {filled})",
        nodes.len(),
        sources.len()
    ))
}

fn read_place_id(root: &Path) -> u64 {
    let path = root.join("manifest.json");
    File::open(path)
        .ok()
        .and_then(|file| serde_json::from_reader::<_, ManifestMeta>(BufReader::new(file)).ok())
        .and_then(|meta| meta.place_id)
        .unwrap_or(0)
}

fn read_scripts(root: &Path, cancel: &CancelToken) -> Result<Vec<ScriptRecord>> {
    let path = root.join("manifest.partial.jsonl");
    if !path.is_file() {
        return Err("Native export is missing manifest.partial.jsonl".into());
    }
    let file = cancel.open_input(&path)?;
    let reader = BufReader::new(file);
    let mut out = Vec::new();
    for line in reader.lines() {
        cancel.check()?;
        let line = line?;
        let trimmed = line.trim().trim_start_matches('\u{feff}');
        if trimmed.is_empty() {
            continue;
        }
        out.push(serde_json::from_str::<ScriptRecord>(trimmed)?);
    }
    Ok(out)
}

fn read_remotes(root: &Path, cancel: &CancelToken) -> Result<Vec<RemoteRecord>> {
    let json_path = root.join("remotes.json");
    if json_path.is_file() {
        let value: Value = serde_json::from_reader(BufReader::new(cancel.open_input(&json_path)?))?;
        if let Some(array) = value.as_array() {
            let mut out = Vec::with_capacity(array.len());
            for item in array {
                cancel.check()?;
                out.push(RemoteRecord::deserialize(item)?);
            }
            return Ok(out);
        }
    }
    let partial = root.join("remotes.partial.jsonl");
    if !partial.is_file() {
        return Ok(Vec::new());
    }
    let reader = BufReader::new(cancel.open_input(&partial)?);
    let mut out = Vec::new();
    for line in reader.lines() {
        cancel.check()?;
        let line = line?;
        let trimmed = line.trim().trim_start_matches('\u{feff}');
        if trimmed.is_empty() {
            continue;
        }
        out.push(serde_json::from_str(trimmed)?);
    }
    Ok(out)
}

fn resolve_under_root(root: &Path, relative: &str) -> Result<PathBuf> {
    let rel_path = Path::new(relative);
    if rel_path.is_absolute()
        || rel_path.components().any(|c| {
            matches!(
                c,
                std::path::Component::ParentDir
                    | std::path::Component::RootDir
                    | std::path::Component::Prefix(_)
            )
        })
    {
        return Err("Bytecode path escapes native export root".into());
    }
    let candidate = root.join(relative.replace('/', std::path::MAIN_SEPARATOR_STR));
    let canon = candidate.canonicalize().unwrap_or(candidate);
    if !canon.starts_with(root) {
        return Err("Bytecode path escapes native export root".into());
    }
    Ok(canon)
}

type BuiltHierarchy = (Vec<Node>, HashMap<String, Arc<[u8]>>, Vec<Value>);

fn build_hierarchy(
    root: &Path,
    scripts: &[ScriptRecord],
    tovek_sources: &HashMap<usize, Arc<[u8]>>,
    remotes: &[RemoteRecord],
    cancel: &CancelToken,
) -> Result<BuiltHierarchy> {
    let mut nodes: Vec<Node> = Vec::new();
    let mut id_by_path: HashMap<String, String> = HashMap::new();
    let mut sources: HashMap<String, Arc<[u8]>> = HashMap::new();
    let mut recovery = Vec::new();

    let ensure_ancestors = |ancestors: &[String],
                            nodes: &mut Vec<Node>,
                            id_by_path: &mut HashMap<String, String>,
                            cancel: &CancelToken|
     -> Result<Option<String>> {
        let mut parent: Option<String> = None;
        let mut key = String::new();
        for (index, part) in ancestors.iter().enumerate() {
            cancel.check()?;
            if index != 0 {
                key.push('\u{1f}');
            }
            key.push_str(part);
            if let Some(existing) = id_by_path.get(&key).cloned() {
                parent = Some(existing);
                continue;
            }
            let class_name = if index == 0 {
                part.clone()
            } else {
                "Folder".to_owned()
            };
            let id = format!("n{}", nodes.len());
            nodes.push(Node {
                id: id.clone(),
                parent_id: parent.clone(),
                name: part.clone(),
                class_name,
                source_file: None,
                status: None,
                error: None,
            });
            id_by_path.insert(key.clone(), id.clone());
            parent = Some(id);
        }
        Ok(parent)
    };

    // Scripts first so script containers become real script nodes when child scripts exist under them.
    let mut script_leaf_ids: HashMap<String, String> = HashMap::new();
    for (idx, script) in scripts.iter().enumerate() {
        cancel.check()?;
        if !is_script_class(&script.class_name) {
            continue;
        }
        let (parts, _mapping) = remap_script_path(script);
        if parts.is_empty() {
            continue;
        }
        let parent = ensure_ancestors(
            &parts[..parts.len() - 1],
            &mut nodes,
            &mut id_by_path,
            cancel,
        )?;
        let full_key = parts.join("\u{1f}");
        let leaf_name = if script.name.trim().is_empty() {
            parts.last().cloned().unwrap_or_else(|| "Script".to_owned())
        } else {
            script.name.clone()
        };

        // Preserve distinct sibling scripts with the same path instead of overwriting earlier scripts.
        let id = if let Some(existing_id) = id_by_path.get(&full_key).cloned() {
            let existing_is_script = nodes
                .iter()
                .find(|n| n.id == existing_id)
                .is_some_and(|n| is_script_class(&n.class_name));
            if !existing_is_script {
                // Upgrade placeholder Folder ancestor into the actual script node.
                if let Some(node) = nodes.iter_mut().find(|n| n.id == existing_id) {
                    node.class_name = script.class_name.clone();
                    node.name = leaf_name;
                }
                script_leaf_ids.insert(full_key, existing_id.clone());
                existing_id
            } else {
                // Distinct sibling script sharing the same Roblox path: allocate a separate node ID.
                let new_id = format!("n{}", nodes.len());
                nodes.push(Node {
                    id: new_id.clone(),
                    parent_id: parent,
                    name: leaf_name,
                    class_name: script.class_name.clone(),
                    source_file: None,
                    status: None,
                    error: None,
                });
                new_id
            }
        } else {
            let new_id = format!("n{}", nodes.len());
            nodes.push(Node {
                id: new_id.clone(),
                parent_id: parent,
                name: leaf_name,
                class_name: script.class_name.clone(),
                source_file: None,
                status: None,
                error: None,
            });
            id_by_path.insert(full_key.clone(), new_id.clone());
            script_leaf_ids.insert(full_key, new_id.clone());
            new_id
        };

        if let Some(node) = nodes.iter_mut().find(|n| n.id == id) {
            node.status = Some(script.status.clone());
            node.error = script.error.clone();
            node.source_file = script.source_file.clone();
        }
        if let Some(bytes) = tovek_sources.get(&idx) {
            sources.insert(id.clone(), bytes.clone());
        } else {
            let recoverable = matches!(
                script.status.as_str(),
                "decompiled" | "cached" | "duplicate" | "tovek" | "tovek-dispatcher" | "fission"
            ) || script.status.starts_with("fallback:");
            if recoverable && let Some(bytes) = load_source_bytes(root, script)? {
                sources.insert(id.clone(), Arc::<[u8]>::from(bytes));
            }
        }
        recovery.push(json!({
            "id": id,
            "robloxPath": script.roblox_path,
            "status": script.status,
            "decompiler": script.decompiler,
            "bytecodeFile": script.bytecode_file,
        }));
    }

    for remote in remotes {
        cancel.check()?;
        let (parts, _mapping) = remap_remote_path(remote);
        if parts.is_empty() {
            continue;
        }
        let parent = ensure_ancestors(
            &parts[..parts.len() - 1],
            &mut nodes,
            &mut id_by_path,
            cancel,
        )?;
        let full_key = parts.join("\u{1f}");
        let leaf_name = if remote.name.trim().is_empty() {
            parts.last().cloned().unwrap_or_else(|| "Remote".to_owned())
        } else {
            remote.name.clone()
        };

        if let Some(existing_id) = id_by_path.get(&full_key).cloned() {
            let existing_is_script = nodes
                .iter()
                .find(|n| n.id == existing_id)
                .is_some_and(|n| is_script_class(&n.class_name));
            if existing_is_script {
                // Keep script intact; place colliding remote as a same-parent sibling.
                let sibling_name =
                    format!("{}_{}", leaf_name, sanitize_component(&remote.class_name));
                let sibling_key = match full_key.rsplit_once('\u{1f}') {
                    Some((prefix, _)) => format!("{prefix}\u{1f}{sibling_name}"),
                    None => sibling_name.clone(),
                };
                id_by_path.entry(sibling_key).or_insert_with(|| {
                    let id = format!("n{}", nodes.len());
                    nodes.push(Node {
                        id: id.clone(),
                        parent_id: parent,
                        name: sibling_name,
                        class_name: remote.class_name.clone(),
                        source_file: None,
                        status: None,
                        error: None,
                    });
                    id
                });
            }
            continue;
        }

        let id = format!("n{}", nodes.len());
        nodes.push(Node {
            id: id.clone(),
            parent_id: parent,
            name: leaf_name,
            class_name: remote.class_name.clone(),
            source_file: None,
            status: None,
            error: None,
        });
        id_by_path.insert(full_key, id);
    }

    Ok((nodes, sources, recovery))
}

fn is_script_class(class_name: &str) -> bool {
    matches!(class_name, "Script" | "LocalScript" | "ModuleScript")
}

fn load_source_bytes(root: &Path, script: &ScriptRecord) -> Result<Option<Vec<u8>>> {
    let mut candidates = Vec::new();
    if let Some(source) = &script.source_file {
        let relative = PathBuf::from(source.replace('/', std::path::MAIN_SEPARATOR_STR));
        if relative.is_absolute() {
            candidates.push(relative.clone());
        }
        candidates.push(root.join(&relative));
    }
    if let Some(hash) = &script.bytecode_hash {
        candidates.push(root.join("sources").join(format!("{hash}.luau")));
    }
    for candidate in candidates {
        if let Ok(canon) = candidate.canonicalize()
            && canon.starts_with(root)
            && canon.is_file()
        {
            return Ok(Some(fs::read(canon)?));
        }
    }
    Ok(None)
}

fn remap_script_path(record: &ScriptRecord) -> (Vec<String>, &'static str) {
    let raw = normalized_path(&record.path_segments, &record.roblox_path);
    if raw.len() >= 3 && raw[0] == "Players" {
        match raw[2].as_str() {
            "PlayerGui" => {
                let mut mapped = vec!["StarterGui".to_owned()];
                mapped.extend(raw[3..].iter().map(|part| sanitize_component(part)));
                return (mapped, "PlayerGui -> StarterGui");
            }
            "PlayerScripts" => {
                let mut mapped = vec![
                    "StarterPlayer".to_owned(),
                    "StarterPlayerScripts".to_owned(),
                ];
                mapped.extend(raw[3..].iter().map(|part| sanitize_component(part)));
                return (mapped, "PlayerScripts -> StarterPlayerScripts");
            }
            _ => {}
        }
    }
    if raw.len() == 1 && record.class_name == "LocalScript" {
        return (
            vec![
                "ReplicatedFirst".to_owned(),
                sanitize_component(&record.name),
            ],
            "detached LocalScript -> ReplicatedFirst",
        );
    }
    if is_known_service(raw.first().map(String::as_str)) {
        return (
            raw.iter().map(|part| sanitize_component(part)).collect(),
            "direct",
        );
    }
    let mut mapped = vec!["ReplicatedStorage".to_owned(), "_RuntimeOrphans".to_owned()];
    mapped.extend(raw.iter().map(|part| sanitize_component(part)));
    (
        mapped,
        "runtime orphan -> ReplicatedStorage/_RuntimeOrphans",
    )
}

fn remap_remote_path(record: &RemoteRecord) -> (Vec<String>, &'static str) {
    let raw = normalized_path(&record.path_segments, &record.roblox_path);
    if raw.len() >= 3 && raw[0] == "Players" {
        match raw[2].as_str() {
            "PlayerGui" => {
                let mut mapped = vec!["StarterGui".to_owned()];
                mapped.extend(raw[3..].iter().map(|part| sanitize_component(part)));
                return (mapped, "PlayerGui -> StarterGui");
            }
            "PlayerScripts" => {
                let mut mapped = vec![
                    "StarterPlayer".to_owned(),
                    "StarterPlayerScripts".to_owned(),
                ];
                mapped.extend(raw[3..].iter().map(|part| sanitize_component(part)));
                return (mapped, "PlayerScripts -> StarterPlayerScripts");
            }
            _ => {}
        }
    }
    if is_known_service(raw.first().map(String::as_str)) {
        return (
            raw.iter().map(|part| sanitize_component(part)).collect(),
            "direct",
        );
    }
    let mut mapped = vec!["ReplicatedStorage".to_owned(), "_RuntimeOrphans".to_owned()];
    mapped.extend(raw.iter().map(|part| sanitize_component(part)));
    (
        mapped,
        "runtime orphan -> ReplicatedStorage/_RuntimeOrphans",
    )
}

fn is_known_service(name: Option<&str>) -> bool {
    matches!(
        name,
        Some(
            "Lighting"
                | "ReplicatedFirst"
                | "ReplicatedStorage"
                | "StarterGui"
                | "StarterPlayer"
                | "Workspace"
                | "StarterPack"
                | "SoundService"
                | "Teams"
                | "Chat"
                | "TextChatService"
                | "MaterialService"
        )
    )
}

fn normalized_path(path_segments: &[String], roblox_path: &str) -> Vec<String> {
    if path_segments.is_empty() {
        roblox_path
            .split('.')
            .filter(|part| !part.is_empty())
            .map(str::to_owned)
            .collect()
    } else {
        path_segments.to_vec()
    }
}

fn sanitize_component(value: &str) -> String {
    let trimmed = value.trim();
    if trimmed.is_empty() {
        return "_unnamed".to_owned();
    }
    trimmed
        .chars()
        .map(|ch| match ch {
            '<' | '>' | ':' | '"' | '/' | '\\' | '|' | '?' | '*' => '_',
            c if c.is_control() => '_',
            c => c,
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::env;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn temp_dir(label: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path = env::temp_dir().join(format!("potassium-native-{label}-{nanos}"));
        fs::create_dir_all(&path).unwrap();
        path
    }

    #[test]
    fn detects_native_export_preserves_duplicate_siblings_and_leaves_input_untouched() {
        let root = temp_dir("detect");
        fs::create_dir_all(root.join("sources")).unwrap();
        fs::write(
            root.join("sources/abc.luau"),
            b"return { ping = function() end }\n",
        )
        .unwrap();
        fs::write(
            root.join("sources/def.luau"),
            b"return { pong = function() end }\n",
        )
        .unwrap();
        let rec1 = json!({
            "index": 1,
            "name": "Util",
            "className": "ModuleScript",
            "robloxPath": "ReplicatedStorage.Util",
            "pathSegments": ["ReplicatedStorage", "Util"],
            "bytecodeHash": "abc",
            "sourceFile": "sources/abc.luau",
            "status": "decompiled",
            "decompiler": "potassium-native"
        });
        let rec2 = json!({
            "index": 2,
            "name": "Util",
            "className": "ModuleScript",
            "robloxPath": "ReplicatedStorage.Util",
            "pathSegments": ["ReplicatedStorage", "Util"],
            "bytecodeHash": "def",
            "sourceFile": "sources/def.luau",
            "status": "decompiled",
            "decompiler": "potassium-native"
        });
        let jsonl = format!(
            "{}\n{}\n",
            serde_json::to_string(&rec1).unwrap(),
            serde_json::to_string(&rec2).unwrap()
        );
        fs::write(root.join("manifest.partial.jsonl"), &jsonl).unwrap();
        fs::write(root.join("remotes.json"), b"[]").unwrap();
        fs::write(
            root.join("manifest.json"),
            serde_json::to_vec(&json!({
                "schemaVersion": 2,
                "format": "potassium-native-export",
                "formatVersion": 1,
                "placeId": 42
            }))
            .unwrap(),
        )
        .unwrap();
        fs::write(root.join("summary.json"), b"{\"processed\":2}").unwrap();

        assert!(is_native_export(&root));
        assert!(is_native_export(&root.join("manifest.partial.jsonl")));
        let summary = inspect(&root, &CancelToken::default()).unwrap();
        assert!(summary.contains("2 scripts"));

        let out = temp_dir("out");
        let opts = ResolveOptions {
            enabled: false,
            allow_auto_update: false,
            application_dir: None,
        };
        let message = convert_with_options(
            &root,
            &out.join("workspace"),
            "Native Fixture",
            &CancelToken::default(),
            &opts,
            None,
        )
        .unwrap();
        assert!(message.contains("Created hierarchy"));
        assert!(out.join("workspace/default.project.json").is_file());
        assert!(out.join("workspace/studio-import-manifest.json").is_file());
        let manifest: Value = serde_json::from_slice(
            &fs::read(out.join("workspace/studio-import-manifest.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(manifest["schemaVersion"], 2);
        assert_eq!(manifest["placeId"], 42);
        let module_nodes: Vec<_> = manifest["nodes"]
            .as_array()
            .unwrap()
            .iter()
            .filter(|n| n["className"] == "ModuleScript")
            .collect();
        assert_eq!(
            module_nodes.len(),
            2,
            "duplicate sibling scripts must both survive"
        );
        assert_eq!(
            fs::read_to_string(root.join("manifest.partial.jsonl")).unwrap(),
            jsonl,
            "input manifest.partial.jsonl must never be modified"
        );
        let _ = fs::remove_dir_all(&root);
        let _ = fs::remove_dir_all(&out);
    }
}
