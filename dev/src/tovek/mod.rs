//! Unified offline Luau bytecode decompiler pipeline:
//! - `config`: configuration, discovery, cache paths, job/summary types.
//! - `updater`: verified GitHub auto-updater (`Kiet1308/Tovek`) & version probing.
//! - `passes`: parallel `decompile-folder` (Pass 1 / 1b / 2 / 2b) & negative cache.
//! - `fission`: Pass 0, Fission (`Fission.Batch`) first when it is present.
//! - `fallback`: single-file worker pool & Pass 3 `fallbackDecompilers` chain.
//! - Pass 4 delegates to `crate::bytecode::render_disasm_fallback`.

pub mod config;
pub mod fallback;
pub mod fission;
pub mod passes;
pub mod updater;

pub use config::{
    BytecodeJob, FallbackDecompiler, ResolveOptions, ResolveOutcome, ResolvedSource,
    TovekCacheStats, TovekConfig, TovekSummary, default_cache_dir, encode_base64, load_config,
    managed_install_root, summary_json, validate_bytecode_header,
};
pub use updater::{UpdateOutcome, update_tovek};

use crate::Result;
use crate::control::CancelToken;
use config::{MAX_SINGLE_BYTECODE_BYTES, ValidatedJob};
use fallback::{run_fallback_chain, run_single_file_tovek};
use passes::run_tovek_folder_passes;
use std::{collections::HashSet, fs, path::Path, sync::Arc};
use updater::{maybe_auto_update, probe_version};

/// Resolves missing script sources from dumped Luau bytecode files without touching input folders.
pub fn resolve_sources(
    jobs: &[BytecodeJob],
    export_root: Option<&Path>,
    options: &ResolveOptions,
    cancel: &CancelToken,
    mut progress: Option<&mut dyn FnMut(&str)>,
) -> Result<ResolveOutcome> {
    let mut outcome = ResolveOutcome::default();
    outcome.summary.enabled = options.enabled;
    if !options.enabled || jobs.is_empty() {
        outcome.summary.mode = if options.enabled {
            "none".to_owned()
        } else {
            "disabled".to_owned()
        };
        return Ok(outcome);
    }

    let mut config = load_config(options.application_dir.as_deref(), export_root);
    let cache_dir = default_cache_dir(options.application_dir.as_deref(), &config);
    outcome.summary.cache_dir = Some(cache_dir.display().to_string());

    // Deduplicate jobs by cache_key, transparently unpack RSB1/Zstd containers,
    // validate Luau bytecode headers, and auto-detect opcode decode key (203 vs 1).
    let mut unique_jobs: Vec<ValidatedJob> = Vec::new();
    let mut seen = HashSet::new();
    for job in jobs {
        cancel.check()?;
        if !seen.insert(job.cache_key.clone()) {
            continue;
        }
        let meta = match fs::metadata(&job.bytecode_path) {
            Ok(meta) if meta.is_file() => meta,
            _ => {
                outcome.errors.insert(
                    job.cache_key.clone(),
                    "Bytecode file missing on disk".into(),
                );
                outcome.summary.skipped_invalid_bytecode += 1;
                continue;
            }
        };
        if meta.len() > MAX_SINGLE_BYTECODE_BYTES {
            outcome.errors.insert(
                job.cache_key.clone(),
                format!(
                    "Bytecode exceeds {} MiB safety limit",
                    MAX_SINGLE_BYTECODE_BYTES / (1024 * 1024)
                ),
            );
            outcome.summary.skipped_invalid_bytecode += 1;
            continue;
        }
        let raw_bytes = fs::read(&job.bytecode_path)?;
        let (bytes, container) = match crate::bytecode::normalize_bytecode(&raw_bytes) {
            Ok(pair) => pair,
            Err(reason) => {
                outcome.errors.insert(job.cache_key.clone(), reason);
                outcome.summary.skipped_invalid_bytecode += 1;
                continue;
            }
        };
        if container != crate::bytecode::BytecodeContainer::Raw {
            outcome.summary.unpacked_containers += 1;
        }
        let decode_key = match crate::bytecode::parse_chunk(&bytes) {
            Ok(chunk) if !chunk.protos.is_empty() => {
                crate::bytecode::detect_decode_key(&chunk, job.roblox_encoded)
            }
            _ => {
                if job.roblox_encoded {
                    203
                } else {
                    1
                }
            }
        };
        unique_jobs.push(ValidatedJob {
            cache_key: job.cache_key.clone(),
            bytes,
            decode_key,
            container,
        });
    }
    // Sort deterministically by cache_key so staged filenames are identical across runs
    // and across different exports sharing the same bytecode hash (maximizing Tovek cache hits).
    unique_jobs.sort_by(|a, b| a.cache_key.cmp(&b.cache_key));

    outcome.summary.unique_bytecodes = unique_jobs.len();
    if unique_jobs.is_empty() {
        outcome.summary.mode = "skipped-invalid".to_owned();
        return Ok(outcome);
    }

    // Pass 0: Fission gets far more functions right than Tovek on Roblox code, so it
    // goes first; Tovek and the passes after it only see what Fission did not decompile.
    if let Some(exe) = config.fission_exe().map(Path::to_path_buf) {
        outcome.summary.fission_path = Some(exe.display().to_string());
        fission::run_fission(
            &exe,
            &config,
            &cache_dir,
            &unique_jobs,
            cancel,
            &mut outcome,
            &mut progress,
        )?;
    }
    let unique_jobs: Vec<ValidatedJob> = unique_jobs
        .into_iter()
        .filter(|job| !outcome.sources.contains_key(&job.cache_key))
        .collect();
    if unique_jobs.is_empty() {
        outcome.summary.mode = "fission".to_owned();
        return Ok(outcome);
    }

    // Probe current Tovek tool version & run optional 24h auto-update check.
    let mut version_text = config
        .tovek_path
        .as_deref()
        .filter(|p| p.is_file())
        .and_then(|p| probe_version(p, cancel));

    if let Some(note) = maybe_auto_update(
        &mut config,
        options,
        &cache_dir,
        version_text.as_deref(),
        cancel,
    ) {
        outcome.summary.update_note = Some(note);
        version_text = config
            .tovek_path
            .as_deref()
            .filter(|p| p.is_file())
            .and_then(|p| probe_version(p, cancel));
    }

    let tovek_exe = config.tovek_path.clone().filter(|p| p.is_file());
    outcome.summary.tool_path = tovek_exe.as_ref().map(|p| p.display().to_string());
    outcome.summary.tool_version = version_text.clone();

    if let Some(exe) = tovek_exe {
        let supports_folder = version_text
            .as_deref()
            .is_some_and(|v| v.to_ascii_lowercase().contains("luau-lifter"));
        if supports_folder {
            outcome.summary.mode = "decompile-folder".to_owned();
            run_tovek_folder_passes(
                &exe,
                &config,
                &cache_dir,
                &unique_jobs,
                cancel,
                &mut outcome,
                &mut progress,
            )?;
        } else {
            outcome.summary.mode = "single-file".to_owned();
            run_single_file_tovek(
                &exe,
                &config,
                &cache_dir,
                &unique_jobs,
                cancel,
                &mut outcome,
                &mut progress,
            )?;
        }
    } else {
        outcome.summary.mode = "unavailable".to_owned();
        for job in &unique_jobs {
            outcome
                .errors
                .entry(job.cache_key.clone())
                .or_insert_with(|| "Tovek executable not configured or not found".to_owned());
        }
    }

    // Pass 3: Optional fallback decompiler chain (LunaUX / PumbaaDev / custom CLI) for unresolved scripts.
    if !config.fallback_decompilers.is_empty() {
        let unresolved: Vec<&ValidatedJob> = unique_jobs
            .iter()
            .filter(|job| !outcome.sources.contains_key(&job.cache_key))
            .collect();
        if !unresolved.is_empty() {
            run_fallback_chain(
                &config.fallback_decompilers,
                &cache_dir,
                &unresolved,
                cancel,
                &mut outcome,
                &mut progress,
            )?;
        }
    }

    // Pass 4: Pure-Rust Luau Bytecode Intelligence & Disassembler fallback when all
    // external decompilers refuse or are unavailable, so AI agents are never completely blind.
    if config.disasm_fallback_enabled() {
        let unresolved: Vec<&ValidatedJob> = unique_jobs
            .iter()
            .filter(|job| !outcome.sources.contains_key(&job.cache_key))
            .collect();
        if !unresolved.is_empty() {
            if let Some(cb) = progress {
                cb(&format!(
                    "Pass 4 bytecode intelligence fallback: {} bytecode(s)...",
                    unresolved.len()
                ));
            }
            for job in unresolved {
                cancel.check()?;
                if let Ok(chunk) = crate::bytecode::parse_chunk(&job.bytes)
                    && !chunk.protos.is_empty()
                {
                    let reason = outcome
                        .errors
                        .get(&job.cache_key)
                        .map(String::as_str)
                        .unwrap_or("External decompiler refused bytecode");
                    let rendered = crate::bytecode::render_disasm_fallback(
                        &chunk,
                        job.container,
                        job.decode_key,
                        reason,
                    );
                    outcome.sources.insert(
                        job.cache_key.clone(),
                        ResolvedSource {
                            bytes: Arc::<[u8]>::from(rendered.into_bytes()),
                            decompiler: "bytecode-disasm".to_owned(),
                            from_cache: false,
                        },
                    );
                    outcome.errors.remove(&job.cache_key);
                    outcome.summary.recovered_disasm += 1;
                }
            }
        }
    }

    outcome.summary.failed = unique_jobs
        .iter()
        .filter(|job| !outcome.sources.contains_key(&job.cache_key))
        .count();

    Ok(outcome)
}

/// Content-derived cache key (FNV-1a 64, no extra dependency) used when an export
/// carries no `bytecodeHash`. Never falls back to a node id or script name, which
/// can collide and make two different scripts share one decompile result.
pub(crate) fn content_cache_key(path: &Path) -> String {
    let mut hash: u64 = 0xcbf29ce484222325;
    if let Ok(bytes) = fs::read(path) {
        for byte in bytes {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(0x100000001b3);
        }
    }
    format!("fnv-{hash:016x}")
}

#[cfg(test)]
mod tests {
    use super::config::{TempDirGuard, make_temp_dir};
    use super::passes::{
        load_negative_cache, looks_like_wrong_decode_key, parse_folder_fail_lines,
        parse_tovek_cache_line, save_negative_cache, should_retry_with_dispatcher,
    };
    use super::*;
    use serde_json::json;
    use std::collections::HashMap;

    #[test]
    fn tovek_auto_update_is_opt_in() {
        assert!(!TovekConfig::default().auto_update_enabled());
        let parsed: TovekConfig = serde_json::from_value(json!({})).unwrap();
        assert!(!parsed.auto_update_enabled());
        let enabled: TovekConfig =
            serde_json::from_value(json!({ "tovekAutoUpdate": true })).unwrap();
        assert!(enabled.auto_update_enabled());
        let disabled: TovekConfig =
            serde_json::from_value(json!({ "tovekAutoUpdate": false })).unwrap();
        assert!(!disabled.auto_update_enabled());
    }

    #[test]
    fn parses_auto_update_switch_values() {
        use super::config::parse_on_off;
        for on in ["1", "true", "YES", " on "] {
            assert_eq!(parse_on_off(on), Some(true), "{on}");
        }
        for off in ["0", "false", "No", "OFF"] {
            assert_eq!(parse_on_off(off), Some(false), "{off}");
        }
        assert_eq!(parse_on_off(""), None);
        assert_eq!(parse_on_off("maybe"), None);
    }

    #[test]
    fn base64_encodes_rfc4648_vectors() {
        assert_eq!(encode_base64(b""), "");
        assert_eq!(encode_base64(b"f"), "Zg==");
        assert_eq!(encode_base64(b"fo"), "Zm8=");
        assert_eq!(encode_base64(b"foo"), "Zm9v");
        assert_eq!(encode_base64(b"foobar"), "Zm9vYmFy");
    }

    #[test]
    fn validates_luau_bytecode_headers() {
        assert!(validate_bytecode_header(b"").is_err());
        assert!(validate_bytecode_header(&[0, 1, 2, 3]).is_err());
        assert!(validate_bytecode_header(&[2, 1, 2, 3]).is_err());
        assert!(validate_bytecode_header(&[15, 1, 2, 3]).is_err());
        assert!(validate_bytecode_header(&[6, 1, 2]).is_err());
        assert_eq!(validate_bytecode_header(&[6, 3, 0, 1]).unwrap(), 6);
        assert_eq!(validate_bytecode_header(&[14, 3, 0, 1]).unwrap(), 14);
    }

    #[test]
    fn parses_tovek_cache_and_fail_lines() {
        let stderr = r#"TOVEK_CACHE {"hits":3,"misses":1,"executable_sha256":"deadbeef"}
FAIL s00001_bad.lua
      a builtin call names another function (math)
"#;
        let mut cache = TovekCacheStats::default();
        parse_tovek_cache_line(stderr, &mut cache);
        assert_eq!(cache.hits, 3);
        assert_eq!(cache.misses, 1);
        assert_eq!(cache.executable_sha256.as_deref(), Some("deadbeef"));

        let fails = parse_folder_fail_lines("", stderr);
        assert_eq!(
            fails.get("s00001_bad.lua").map(String::as_str),
            Some("a builtin call names another function (math)")
        );
    }

    #[cfg(windows)]
    #[test]
    fn single_file_tovek_preserves_outputs_above_64kib_and_uses_cache_without_touching_input() {
        let root = make_temp_dir("tovek-unit").unwrap();
        let _guard = TempDirGuard(root.clone());
        let input_dir = root.join("input");
        let cache_dir = root.join("cache");
        fs::create_dir_all(&input_dir).unwrap();

        let bc_path = input_dir.join("sample.bin");
        let bc_bytes = vec![6_u8, 3, 0, 1, 2, 3, 4, 5];
        fs::write(&bc_path, &bc_bytes).unwrap();

        // Mock CLI emits a > 70 KiB Luau file and writes a call counter file to prove caching.
        let calls_file = root.join("calls.txt");
        let mock_cmd = root.join("mock_tovek.cmd");
        fs::write(
            &mock_cmd,
            format!(
                "@echo off\r\nif \"%1\"==\"--version\" (\r\n  echo mock-tovek 1.0\r\n  exit /b 0\r\n)\r\necho call>>\"{}\"\r\npython -c \"print('-- ' + 'x' * 75000)\"\r\n",
                calls_file.display()
            ),
        )
        .unwrap();

        let cfg = json!({
            "tovekPath": mock_cmd.display().to_string(),
            "tovekArgs": ["-e"],
            "tovekAutoUpdate": false,
            "tovekCacheDir": cache_dir.display().to_string(),
        });
        fs::write(
            input_dir.join("potassium-rojo-tui.json"),
            serde_json::to_vec(&cfg).unwrap(),
        )
        .unwrap();

        let jobs = vec![
            BytecodeJob {
                cache_key: "hash_large".to_owned(),
                bytecode_path: bc_path.clone(),
                roblox_encoded: true,
            },
            BytecodeJob {
                cache_key: "hash_large".to_owned(),
                bytecode_path: bc_path.clone(),
                roblox_encoded: true,
            },
        ];
        let opts = ResolveOptions {
            enabled: true,
            allow_auto_update: false,
            application_dir: None,
        };

        let first = resolve_sources(
            &jobs,
            Some(&input_dir),
            &opts,
            &CancelToken::default(),
            None,
        )
        .unwrap();
        assert_eq!(first.summary.unique_bytecodes, 1);
        assert_eq!(first.summary.recovered_strict, 1);
        let src = first.sources.get("hash_large").unwrap();
        assert!(
            src.bytes.len() > 70_000,
            "output must not truncate at 64 KiB"
        );
        assert!(!src.from_cache);
        assert_eq!(
            fs::read_to_string(&calls_file).unwrap().lines().count(),
            1,
            "duplicate hash must only invoke decompiler once"
        );

        // Input folder must remain untouched (no sources/ or rewritten files created).
        assert!(!input_dir.join("sources").exists());
        assert_eq!(fs::read(&bc_path).unwrap(), bc_bytes);

        // Second run must serve from external cache with zero new process invocations.
        let second = resolve_sources(
            &jobs,
            Some(&input_dir),
            &opts,
            &CancelToken::default(),
            None,
        )
        .unwrap();
        assert_eq!(second.summary.cache.hits, 1);
        assert!(second.sources.get("hash_large").unwrap().from_cache);
        assert_eq!(
            fs::read_to_string(&calls_file).unwrap().lines().count(),
            1,
            "second run must hit external cache"
        );
    }

    #[cfg(windows)]
    #[test]
    fn fallback_decompiler_chain_recovers_when_primary_fails() {
        let root = make_temp_dir("tovek-fb").unwrap();
        let _guard = TempDirGuard(root.clone());
        let input_dir = root.join("input");
        let cache_dir = root.join("cache");
        fs::create_dir_all(&input_dir).unwrap();

        let bc_path = input_dir.join("hard.bin");
        fs::write(&bc_path, [6_u8, 3, 0, 1, 9, 9]).unwrap();

        let failing_tovek = root.join("fail_tovek.cmd");
        fs::write(
            &failing_tovek,
            "@echo off\r\nif \"%1\"==\"--version\" (echo mock-fail & exit /b 0)\r\necho refused 1>&2\r\nexit /b 1\r\n",
        )
        .unwrap();

        let secondary = root.join("lunaux_mock.cmd");
        fs::write(
            &secondary,
            "@echo off\r\necho return \"recovered by fallback\"\r\nexit /b 0\r\n",
        )
        .unwrap();

        let cfg = json!({
            "tovekPath": failing_tovek.display().to_string(),
            "tovekAutoUpdate": false,
            "tovekCacheDir": cache_dir.display().to_string(),
            "fallbackDecompilers": [{
                "name": "lunaux",
                "path": secondary.display().to_string(),
                "args": ["{file}"]
            }]
        });
        fs::write(
            input_dir.join("potassium-rojo-tui.json"),
            serde_json::to_vec(&cfg).unwrap(),
        )
        .unwrap();

        let jobs = vec![BytecodeJob {
            cache_key: "hard_hash".to_owned(),
            bytecode_path: bc_path,
            roblox_encoded: true,
        }];
        let opts = ResolveOptions {
            enabled: true,
            allow_auto_update: false,
            application_dir: None,
        };

        let out = resolve_sources(
            &jobs,
            Some(&input_dir),
            &opts,
            &CancelToken::default(),
            None,
        )
        .unwrap();
        assert_eq!(out.summary.recovered_fallback, 1);
        assert_eq!(out.summary.failed, 0);
        let resolved = out.sources.get("hard_hash").unwrap();
        assert_eq!(resolved.decompiler, "fallback:lunaux");
        assert!(String::from_utf8_lossy(&resolved.bytes).contains("recovered by fallback"));
    }

    #[test]
    fn selective_pass2_skips_non_dispatcher_errors() {
        assert!(!should_retry_with_dispatcher(
            "the output needs more locals at once than Luau allows (200)"
        ));
        assert!(!should_retry_with_dispatcher(
            "a builtin call names another function (math) at prototype 702, pc 49901"
        ));
        assert!(!should_retry_with_dispatcher(
            "an open SETLIST without a proved native constructor"
        ));
        assert!(!should_retry_with_dispatcher(
            "prototype 0, pc 11: cannot preserve open call results across an operation without a tuple-order proof"
        ));
        assert!(should_retry_with_dispatcher(
            "control-flow structuring failed: residual goto/label would be invalid Luau"
        ));
        assert!(should_retry_with_dispatcher(""));
        assert!(should_retry_with_dispatcher("generic unknown failure"));
    }

    #[test]
    fn negative_cache_persists_and_reloads() {
        let dir = make_temp_dir("tovek-neg-cache").unwrap();
        let _guard = TempDirGuard(dir.clone());
        let path = dir.join("failed").join("b1234.json");
        let mut map = HashMap::new();
        map.insert(
            "abc123".to_owned(),
            "needs more locals at once than Luau allows (200)".to_owned(),
        );
        save_negative_cache(&path, &map);
        let reloaded = load_negative_cache(&path);
        assert_eq!(reloaded, map);
    }

    #[test]
    fn detects_wrong_decode_key_errors() {
        assert!(looks_like_wrong_decode_key("invalid opcode 0xfe at pc 3"));
        assert!(looks_like_wrong_decode_key(
            "Failed to parse bytecode header"
        ));
        assert!(!looks_like_wrong_decode_key(
            "control-flow structuring failed: residual goto/label"
        ));
    }

    #[cfg(windows)]
    #[test]
    fn rsb1_container_unpacks_and_pass4_recovers_when_decompiler_refuses() {
        let root = make_temp_dir("tovek-pass4").unwrap();
        let _guard = TempDirGuard(root.clone());
        let input_dir = root.join("input");
        let cache_dir = root.join("cache");
        fs::create_dir_all(&input_dir).unwrap();

        // Load real Luau v14 fixture and wrap it in an XXH32-scrambled RSB1 container.
        let fixture = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/native-export-smoke/bytecode/smoke2.bin");
        let raw_bc = fs::read(&fixture).unwrap();
        let compressed = zstd::stream::encode_all(raw_bc.as_slice(), 1).unwrap();
        let mut plain_rsb1 = Vec::new();
        plain_rsb1.extend_from_slice(b"RSB1");
        plain_rsb1.extend_from_slice(&(raw_bc.len() as u32).to_le_bytes());
        plain_rsb1.extend_from_slice(&compressed);
        let h = crate::bytecode::xxh32(&plain_rsb1, 42).to_le_bytes();
        let scrambled: Vec<u8> = plain_rsb1
            .iter()
            .enumerate()
            .map(|(i, &b)| b ^ h[i & 3].wrapping_add((i as u8).wrapping_mul(41)))
            .collect();

        let bc_path = input_dir.join("scrambled.bin");
        fs::write(&bc_path, &scrambled).unwrap();

        let failing_tovek = root.join("fail_tovek.cmd");
        fs::write(
            &failing_tovek,
            "@echo off\r\nif \"%1\"==\"--version\" (echo mock-fail & exit /b 0)\r\necho refused by mock 1>&2\r\nexit /b 1\r\n",
        )
        .unwrap();

        let cfg = json!({
            "tovekPath": failing_tovek.display().to_string(),
            "tovekAutoUpdate": false,
            "tovekCacheDir": cache_dir.display().to_string(),
            "tovekDisasmFallback": true,
        });
        fs::write(
            input_dir.join("potassium-rojo-tui.json"),
            serde_json::to_vec(&cfg).unwrap(),
        )
        .unwrap();

        let jobs = vec![BytecodeJob {
            cache_key: "rsb1_v14".to_owned(),
            bytecode_path: bc_path,
            roblox_encoded: true, // Intentionally wrong: auto-key detection should flip to 1!
        }];
        let opts = ResolveOptions {
            enabled: true,
            allow_auto_update: false,
            application_dir: None,
        };
        let out = resolve_sources(
            &jobs,
            Some(&input_dir),
            &opts,
            &CancelToken::default(),
            None,
        )
        .unwrap();
        assert_eq!(out.summary.unpacked_containers, 1);
        assert_eq!(out.summary.recovered_disasm, 1);
        assert_eq!(out.summary.failed, 0);
        let src = out.sources.get("rsb1_v14").unwrap();
        assert_eq!(src.decompiler, "bytecode-disasm");
        let text = String::from_utf8_lossy(&src.bytes);
        assert!(text.contains("--!nocheck"));
        assert!(text.contains("container=rsb1-scrambled"));
        assert!(text.contains("key=1"));
        assert!(text.contains("return nil"));
    }
}
