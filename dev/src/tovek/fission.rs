//! Pass 0: Fission (SecondNewtonLaw/Fission, MIT) for bytecode without source.
//!
//! On the project's own Roblox scripts, Fission's 2026-12-29 build recompiles to the
//! same bytecode for 1053 of 1076 functions, against 488 for Tovek (see
//! `dev/scripts/roundtrip_bench.py --static-corpus`). So when `Fission.Batch` is
//! configured or found, it runs first and Tovek only gets what Fission could not do.
//! Fission reads Roblox-encoded opcodes itself (`--kind roblox`), so no decoding here.

use super::config::{
    ResolveOutcome, ResolvedSource, TempDirGuard, TovekConfig, ValidatedJob, make_temp_dir,
    sanitize_stem, tool_cache_bucket,
};
use crate::Result;
use crate::control::CancelToken;
use serde_json::Value;
use std::{
    collections::HashMap,
    fs,
    path::{Path, PathBuf},
    process::Command,
    sync::Arc,
    time::Duration,
};

/// Marks the source so `decompile_polish::detect_provenance` can tell where it came from.
pub const FISSION_HEADER: &str = "-- Decompiled with Fission (SecondNewtonLaw/Fission)\n";

fn fission_args(kind: &str, budget_ms: u64) -> Vec<String> {
    vec![
        "--kind".to_owned(),
        kind.to_owned(),
        "--no-ir".to_owned(),
        "--no-comments".to_owned(),
        "--ext".to_owned(),
        ".bin".to_owned(),
        "--budget-ms".to_owned(),
        budget_ms.to_string(),
    ]
}

/// Successful records of Fission's JSONL output, keyed by input file stem.
pub(crate) fn parse_fission_jsonl(stdout: &[u8]) -> HashMap<String, String> {
    let mut out = HashMap::new();
    for line in String::from_utf8_lossy(stdout).lines() {
        let Ok(record) = serde_json::from_str::<Value>(line) else {
            continue;
        };
        if record.get("status").and_then(Value::as_str) != Some("success") {
            continue;
        }
        let (Some(path), Some(source)) = (
            record.get("path").and_then(Value::as_str),
            record.get("output").and_then(Value::as_str),
        ) else {
            continue;
        };
        if source.trim().is_empty() {
            continue;
        }
        // Fission writes the path as given; split on both separators so a Windows path parses on any host.
        let name = path.rsplit(['/', '\\']).next().unwrap_or(path);
        let stem = name.strip_suffix(".bin").unwrap_or(name);
        out.insert(stem.to_owned(), source.to_owned());
    }
    out
}

pub(crate) fn run_fission(
    exe: &Path,
    config: &TovekConfig,
    cache_dir: &Path,
    jobs: &[ValidatedJob],
    cancel: &CancelToken,
    outcome: &mut ResolveOutcome,
    progress: &mut Option<&mut dyn FnMut(&str)>,
) -> Result<()> {
    let budget_ms = config.fission_budget_ms();
    let cache = cache_dir
        .join("fission")
        .join(tool_cache_bucket(exe, &fission_args("any", budget_ms)));
    fs::create_dir_all(&cache)?;

    // Roblox-encoded and plain bytecode need different `--kind`, so run once per kind.
    let mut by_kind: HashMap<&'static str, Vec<&ValidatedJob>> = HashMap::new();
    for job in jobs {
        cancel.check()?;
        let cached = cache.join(format!("{}.luau", sanitize_stem(&job.cache_key)));
        if let Ok(text) = fs::read(&cached)
            && !text.is_empty()
            && std::str::from_utf8(&text).is_ok()
        {
            outcome.summary.cache.hits += 1;
            outcome.summary.recovered_fission += 1;
            outcome.sources.insert(
                job.cache_key.clone(),
                ResolvedSource {
                    bytes: Arc::<[u8]>::from(text),
                    decompiler: "fission".to_owned(),
                    from_cache: true,
                },
            );
            continue;
        }
        let kind = if job.decode_key == 203 {
            "roblox"
        } else {
            "bytecode"
        };
        by_kind.entry(kind).or_default().push(job);
    }
    if by_kind.is_empty() {
        return Ok(());
    }

    let stage = make_temp_dir("fission")?;
    let _cleanup = TempDirGuard(stage.clone());
    let log_dir = stage.join("logs");
    fs::create_dir_all(&log_dir)?;
    let mut kinds: Vec<_> = by_kind.into_iter().collect();
    kinds.sort_by_key(|(kind, _)| *kind);
    for (kind, group) in kinds {
        cancel.check()?;
        if let Some(cb) = progress.as_deref_mut() {
            cb(&format!("Fission: {} bytecode(s) ({kind})...", group.len()));
        }
        let bc_dir = stage.join(kind);
        fs::create_dir_all(&bc_dir)?;
        let mut stems: HashMap<String, &ValidatedJob> = HashMap::new();
        for (idx, job) in group.iter().enumerate() {
            let stem = format!("{idx:05}_{}", sanitize_stem(&job.cache_key));
            fs::write(bc_dir.join(format!("{stem}.bin")), &job.bytes)?;
            stems.insert(stem, job);
        }
        let out_file: PathBuf = stage.join(format!("{kind}.jsonl"));
        let mut cmd = Command::new(exe);
        cmd.args(fission_args(kind, budget_ms))
            .arg("--out")
            .arg(&out_file)
            .arg(&bc_dir);
        // Fission's own per-input budget bounds each file; this bounds the whole batch.
        let timeout = Duration::from_millis(budget_ms.saturating_mul(group.len() as u64))
            .clamp(Duration::from_secs(60), Duration::from_secs(1800));
        if crate::process::run(
            &mut cmd,
            cancel,
            timeout,
            &log_dir,
            &format!("fission-{kind}"),
        )
        .is_err()
        {
            // Whatever Fission wrote before it stopped is still usable.
            cancel.check()?;
        }
        let records = parse_fission_jsonl(&fs::read(&out_file).unwrap_or_default());
        for (stem, job) in stems {
            let Some(source) = records.get(&stem) else {
                continue;
            };
            let text = format!("{FISSION_HEADER}{source}");
            let _ = fs::write(
                cache.join(format!("{}.luau", sanitize_stem(&job.cache_key))),
                text.as_bytes(),
            );
            outcome.summary.cache.misses += 1;
            outcome.summary.recovered_fission += 1;
            outcome.errors.remove(&job.cache_key);
            outcome.sources.insert(
                job.cache_key.clone(),
                ResolvedSource {
                    bytes: Arc::<[u8]>::from(text.into_bytes()),
                    decompiler: "fission".to_owned(),
                    from_cache: false,
                },
            );
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn jsonl_keeps_successful_records_by_stem() {
        let out = concat!(
            r#"{"path":"C:\\stage\\roblox\\00000_abc.bin","status":"success","output":"print(1)\n"}"#,
            "\n",
            r#"{"path":"/stage/roblox/00001_def.bin","status":"failed_to_deserialize","error":"x"}"#,
            "\n",
            "not json\n",
            r#"{"path":"/stage/roblox/00002_ghi.bin","status":"success","output":"   "}"#,
            "\n",
        );
        let parsed = parse_fission_jsonl(out.as_bytes());
        assert_eq!(parsed.len(), 1);
        assert_eq!(parsed["00000_abc"], "print(1)\n");
    }

    #[test]
    fn roblox_and_plain_bytecode_get_their_own_kind() {
        assert_eq!(&fission_args("roblox", 1000)[..2], ["--kind", "roblox"]);
        assert!(fission_args("bytecode", 1000).contains(&"--no-comments".to_owned()));
    }
}
