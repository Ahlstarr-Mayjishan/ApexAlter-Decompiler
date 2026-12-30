//! Deterministic, scope-safe decompiler post-processing & readability polisher (`--polish`).
//!
//! Modular layout:
//! - `lexer`: lossless Luau token scanner.
//! - `renamer`: collision-proof, shadow-proof semantic variable renamer (`v1`/`u2` -> meaningful names).
//! - `cleanup`: non-destructive `string.char(...)` decoding annotations & quality metrics.

pub mod cleanup;
pub mod deobf;
pub mod lexer;
pub mod params;
pub mod renamer;
pub(crate) mod roblox_api;
pub mod types;

use cleanup::{
    SourceQualityMetrics, annotate_string_char_calls, compute_readability_score, detect_provenance,
    strip_redundant_semicolons,
};
use deobf::{ObfuscationFingerprint, annotate_obfuscated_literals, detect_obfuscation_fingerprint};
use lexer::tokenize;
use renamer::{dedupe_service_aliases, rename_anonymous_locals};
use serde::Serialize;
use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use types::{InferredFunctionSig, InferredLocal, infer_types, inject_type_comments};

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PolishResult {
    pub source: String,
    pub changed: bool,
    pub renames: BTreeMap<String, String>,
    pub inferred_signatures: Vec<InferredFunctionSig>,
    /// `local` declarations typed from the Roblox API (see `types::infer_api_types`).
    pub inferred_locals: Vec<InferredLocal>,
    pub obfuscation: ObfuscationFingerprint,
    pub decoded_obfuscated_literals: usize,
    pub metrics: SourceQualityMetrics,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BatchPolishSummary {
    pub files_scanned: usize,
    pub files_modified: usize,
    pub total_renames: usize,
    pub total_decoded_string_chars: usize,
    pub total_decoded_obf_literals: usize,
    pub obfuscated_files: usize,
    pub average_readability_score: f64,
    pub provenance_counts: BTreeMap<String, usize>,
    pub top_renamed_files: Vec<FilePolishEntry>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct FilePolishEntry {
    pub path: String,
    pub renames: usize,
    pub decoded_string_chars: usize,
    pub readability_score: u8,
    pub provenance: String,
}

/// Polish one decompiled Luau source string cleanly and idempotently.
pub fn polish_luau_source(source: &str) -> PolishResult {
    polish_luau_source_with_options(source, false)
}

/// Polish one decompiled Luau source string, optionally inserting `-- @inferred-params` and
/// `-- @inferred-locals` annotations.
pub fn polish_luau_source_with_options(source: &str, annotate_types: bool) -> PolishResult {
    let provenance = detect_provenance(source);
    let total_lines = source.lines().count();
    let obfuscation = detect_obfuscation_fingerprint(source);
    let tokens = tokenize(source);
    let renamed = rename_anonymous_locals(source, &tokens);
    let tokens_after = if renamed.renames.is_empty() {
        tokens
    } else {
        tokenize(&renamed.source)
    };
    let (deduped_src, deduped_services) = dedupe_service_aliases(&renamed.source, &tokens_after);
    let tokens_after = if deduped_services > 0 {
        tokenize(&deduped_src)
    } else {
        tokens_after
    };
    let (param_src, renamed_params) = params::rename_parameters(&deduped_src, &tokens_after);
    let tokens_after = if renamed_params > 0 {
        tokenize(&param_src)
    } else {
        tokens_after
    };
    let (semi_src, stripped_semis) = strip_redundant_semicolons(&param_src, &tokens_after);
    let tokens_after = if stripped_semis > 0 {
        tokenize(&semi_src)
    } else {
        tokens_after
    };
    let (after_sc, decoded_string_chars) = annotate_string_char_calls(&semi_src, &tokens_after);
    let tokens_after_sc = if decoded_string_chars > 0 {
        tokenize(&after_sc)
    } else {
        tokens_after
    };
    let (after_obf, decoded_obfuscated_literals) =
        annotate_obfuscated_literals(&after_sc, &tokens_after_sc);
    let tokens_after_obf = if decoded_obfuscated_literals > 0 {
        tokenize(&after_obf)
    } else {
        tokens_after_sc
    };
    let (inferred_signatures, inferred_locals) = infer_types(&after_obf, &tokens_after_obf);
    let final_src = if annotate_types {
        inject_type_comments(&after_obf, &inferred_signatures, &inferred_locals).0
    } else {
        after_obf
    };
    let remaining_anon = renamed
        .anon_local_decls
        .saturating_sub(renamed.renames.len());
    let readability_score = compute_readability_score(provenance, total_lines, remaining_anon);
    let changed = final_src != source;

    PolishResult {
        source: final_src,
        changed,
        renames: renamed.renames.clone(),
        inferred_signatures,
        inferred_locals,
        obfuscation,
        decoded_obfuscated_literals,
        metrics: SourceQualityMetrics {
            provenance: provenance.to_owned(),
            total_lines,
            anon_local_decls: renamed.anon_local_decls,
            renamed_count: renamed.renames.len() + renamed_params,
            decoded_string_chars,
            readability_score,
        },
    }
}

fn collect_luau_files(root: &Path, out: &mut Vec<PathBuf>) -> Result<(), String> {
    if root.is_file() {
        if root.extension().and_then(|e| e.to_str()) == Some("luau")
            || root.extension().and_then(|e| e.to_str()) == Some("lua")
        {
            out.push(root.to_path_buf());
        }
        return Ok(());
    }
    let entries =
        fs::read_dir(root).map_err(|e| format!("Could not read {}: {e}", root.display()))?;
    for entry in entries {
        let entry = entry.map_err(|e| format!("Dir entry error: {e}"))?;
        let path = entry.path();
        let name = entry.file_name();
        let name_str = name.to_string_lossy();
        if path.is_dir() {
            if matches!(name_str.as_ref(), "_ref" | ".git" | "target" | ".build") {
                continue;
            }
            collect_luau_files(&path, out)?;
        } else if matches!(
            path.extension().and_then(|e| e.to_str()),
            Some("luau" | "lua")
        ) {
            out.push(path);
        }
    }
    Ok(())
}

/// Polish one `.luau` file or an entire converted Rojo workspace (skipping `_ref/`).
/// - When `in_place == false` and `out_dir.is_none()`, runs in **dry-run audit mode** without
///   modifying any file on disk.
/// - When `out_dir` is provided, writes polished files mirroring relative paths under `out_dir`.
/// - When `in_place == true`, overwrites only files whose polished content changed.
pub fn polish_path(
    input: &Path,
    out_dir: Option<&Path>,
    in_place: bool,
) -> Result<BatchPolishSummary, String> {
    polish_path_with_options(input, out_dir, in_place, false)
}

pub fn polish_path_with_options(
    input: &Path,
    out_dir: Option<&Path>,
    in_place: bool,
    annotate_types: bool,
) -> Result<BatchPolishSummary, String> {
    if in_place && out_dir.is_some() {
        return Err("Specify either --in-place or --out, not both".into());
    }
    let mut files = Vec::new();
    collect_luau_files(input, &mut files)?;
    files.sort();

    let mut files_modified = 0usize;
    let mut total_renames = 0usize;
    let mut total_decoded = 0usize;
    let mut total_obf_decoded = 0usize;
    let mut obfuscated_files = 0usize;
    let mut score_sum = 0u64;
    let mut provenance_counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut entries: Vec<FilePolishEntry> = Vec::new();

    for path in &files {
        let raw = fs::read_to_string(path)
            .map_err(|e| format!("Failed reading {}: {e}", path.display()))?;
        let res = polish_luau_source_with_options(&raw, annotate_types);
        *provenance_counts
            .entry(res.metrics.provenance.clone())
            .or_insert(0) += 1;
        score_sum += res.metrics.readability_score as u64;
        total_renames += res.metrics.renamed_count;
        total_decoded += res.metrics.decoded_string_chars;
        total_obf_decoded += res.decoded_obfuscated_literals;
        if res.obfuscation.detected {
            obfuscated_files += 1;
        }

        if res.changed {
            files_modified += 1;
            if in_place {
                fs::write(path, &res.source)
                    .map_err(|e| format!("Failed writing {}: {e}", path.display()))?;
            } else if let Some(dest_root) = out_dir {
                let rel = if input.is_dir() {
                    path.strip_prefix(input).unwrap_or(path)
                } else {
                    Path::new(path.file_name().unwrap_or_default())
                };
                let dest = dest_root.join(rel);
                if let Some(parent) = dest.parent() {
                    fs::create_dir_all(parent)
                        .map_err(|e| format!("Failed creating {}: {e}", parent.display()))?;
                }
                fs::write(&dest, &res.source)
                    .map_err(|e| format!("Failed writing {}: {e}", dest.display()))?;
            }
        } else if let Some(dest_root) = out_dir {
            let rel = if input.is_dir() {
                path.strip_prefix(input).unwrap_or(path)
            } else {
                Path::new(path.file_name().unwrap_or_default())
            };
            let dest = dest_root.join(rel);
            if let Some(parent) = dest.parent() {
                fs::create_dir_all(parent)
                    .map_err(|e| format!("Failed creating {}: {e}", parent.display()))?;
            }
            fs::write(&dest, &raw)
                .map_err(|e| format!("Failed writing {}: {e}", dest.display()))?;
        }

        if res.metrics.renamed_count > 0 || res.metrics.decoded_string_chars > 0 {
            let rel_disp = if input.is_dir() {
                path.strip_prefix(input)
                    .unwrap_or(path)
                    .to_string_lossy()
                    .replace('\\', "/")
            } else {
                path.file_name()
                    .map(|n| n.to_string_lossy().into_owned())
                    .unwrap_or_default()
            };
            entries.push(FilePolishEntry {
                path: rel_disp,
                renames: res.metrics.renamed_count,
                decoded_string_chars: res.metrics.decoded_string_chars,
                readability_score: res.metrics.readability_score,
                provenance: res.metrics.provenance,
            });
        }
    }

    entries.sort_by(|a, b| b.renames.cmp(&a.renames).then_with(|| a.path.cmp(&b.path)));
    entries.truncate(25);

    let avg = if files.is_empty() {
        0.0
    } else {
        ((score_sum as f64) / (files.len() as f64) * 10.0).round() / 10.0
    };

    Ok(BatchPolishSummary {
        files_scanned: files.len(),
        files_modified,
        total_renames,
        total_decoded_string_chars: total_decoded,
        total_decoded_obf_literals: total_obf_decoded,
        obfuscated_files,
        average_readability_score: avg,
        provenance_counts,
        top_renamed_files: entries,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn renames_roblox_patterns_safely_and_is_idempotent() {
        let input = r#"-- Decompiled with Potassium's decompiler.
local v1 = game:GetService("MarketplaceService")
local v2 = require(Mods:WaitForChild("ItemDatabase"))
local v3 = Frames:WaitForChild("ProductButton"):Clone()
local u1 = {}
u1.__index = u1
u1.__type = "Signal"
local v4 = string.char(72, 101, 108, 108, 111)
v3.Visible = true
v3.Parent = container
local t = { v1 = "keep_table_key", sub = obj.v1 }
print(v1, v2, u1, v4, t)
"#;
        let first = polish_luau_source(input);
        assert!(first.changed);
        assert_eq!(
            first.renames.get("v1").map(String::as_str),
            Some("MarketplaceService")
        );
        assert_eq!(
            first.renames.get("v2").map(String::as_str),
            Some("ItemDatabase")
        );
        assert_eq!(
            first.renames.get("v3").map(String::as_str),
            Some("productButton")
        );
        assert_eq!(first.renames.get("u1").map(String::as_str), Some("Signal"));
        assert!(first.source.contains("productButton.Visible = true"));
        assert!(first.source.contains("Signal.__index = Signal"));
        assert!(
            first.source.contains("v1 = \"keep_table_key\""),
            "must not touch table key"
        );
        assert!(
            first.source.contains("obj.v1"),
            "must not touch member access"
        );
        assert!(first.source.contains("--[[ \"Hello\" ]]"));

        // Strictly idempotent on second pass
        let second = polish_luau_source(&first.source);
        assert!(!second.changed);
        assert_eq!(second.source, first.source);
    }

    #[test]
    fn skips_shadowed_and_colliding_locals_without_corruption() {
        let input = r#"local v1 = game:GetService("Players")
local function inner()
    local v1 = game:GetService("Lighting")
    return v1
end
local Players = "existing"
local v2 = game:GetService("Players")
return v1, inner, Players, v2
"#;
        let res = polish_luau_source(input);
        // v1 declared twice -> skipped for safety
        assert!(!res.renames.contains_key("v1"));
        // Players already exists -> v2 gets Players2 instead of colliding
        assert_eq!(res.renames.get("v2").map(String::as_str), Some("Players2"));
        assert!(res.source.contains("local Players = \"existing\""));
        assert!(
            res.source
                .contains("local Players2 = game:GetService(\"Players\")")
        );
    }

    #[test]
    fn infers_parameter_types_and_struct_shapes_from_body_usage() {
        let input = r#"local function CreateButton(p1, p2, p3, p4)
    local id = p1.ID
    if p1.Tokens > 0 and p1.Owned then
        p2:FireServer(id)
    end
    local btn = p3:WaitForChild("Template"):Clone()
    btn.Parent = p4
end"#;
        let res = polish_luau_source(input);
        let sig = res
            .inferred_signatures
            .iter()
            .find(|f| f.name == "CreateButton")
            .expect("expected inferred signature for CreateButton");
        let by_name: BTreeMap<&str, &str> = sig
            .params
            .iter()
            .map(|p| (p.name.as_str(), p.inferred_type.as_str()))
            .collect();
        assert_eq!(by_name.get("p1"), Some(&"{ ID, Owned, Tokens }"));
        assert_eq!(by_name.get("p2"), Some(&"RemoteEvent"));
        assert_eq!(by_name.get("p3"), Some(&"Instance"));
        assert_eq!(by_name.get("p4"), Some(&"Instance"));

        let annotated = polish_luau_source_with_options(input, true);
        assert!(annotated.source.contains("-- @inferred-params p1: { ID, Owned, Tokens }, p2: RemoteEvent, p3: Instance, p4: Instance"));
        // Idempotent when run twice
        let annotated2 = polish_luau_source_with_options(&annotated.source, true);
        assert_eq!(annotated2.source, annotated.source);
    }

    #[test]
    fn detects_obfuscation_fingerprint_and_decodes_byte_escapes_and_bxor() {
        let input = r#"-- This file was protected using MoonSec V3
local s = "\072\101\108\108\111"
local h = "\x57\x6f\x72\x6c\x64"
local k = bit32.bxor(0x41, 0x20)
local function dispatch(p1, p2)
    p1:FireServer(p2.Name, p2.Damage)
end
return s, h, k, dispatch
"#;
        let res = polish_luau_source_with_options(input, true);
        assert!(res.obfuscation.detected);
        assert_eq!(res.obfuscation.family, "MoonSec");
        assert_eq!(res.decoded_obfuscated_literals, 3);
        assert!(res.source.contains("--[[ \"Hello\" ]]"));
        assert!(res.source.contains("--[[ \"World\" ]]"));
        assert!(
            res.source
                .contains("-- @inferred-params p1: RemoteEvent, p2: { Damage, Name }")
        );
        assert!(res.source.contains("--[[ 97 'a' ]]"));
        let res2 = polish_luau_source(&res.source);
        assert!(!res2.changed);
    }

    #[test]
    fn dehashes_md5_identifiers_and_folds_table_concat_and_string_concat() {
        let input = r#"local _6fd18d0bbba9a233f86971a6c37d16d5 = game:GetService("RunService")
local F08cd6dc91a691dccdebaa138ead8ae84 = game.Players.LocalPlayer
local p3 = F08cd6dc91a691dccdebaa138ead8ae84.Character
local a = table.concat({"Re", "mo", "te"})
local b = "Fi" .. "re" .. "Server"
return _6fd18d0bbba9a233f86971a6c37d16d5, p3, a, b
"#;
        let res = polish_luau_source(input);
        assert_eq!(
            res.renames.get("_6fd18d0bbba9a233f86971a6c37d16d5"),
            Some(&"RunService".to_owned())
        );
        assert_eq!(
            res.renames.get("F08cd6dc91a691dccdebaa138ead8ae84"),
            Some(&"localPlayer".to_owned())
        );
        assert_eq!(res.renames.get("p3"), Some(&"character".to_owned()));
        assert!(res.source.contains("--[[ \"Remote\" ]]"));
        assert!(res.source.contains("--[[ \"FireServer\" ]]"));
        // Idempotent on second pass
        let res2 = polish_luau_source(&res.source);
        assert!(!res2.changed);
    }

    #[test]
    fn annotation_comments_survive_closing_brackets_in_decoded_text() {
        // Decoded text that contains `]]` (or `]]]`) used to be escaped as `] ]`,
        // which still closed `--[[ ... ]]` early for `]]]` and left `" ]]` as code.
        let input = r#"local a = "\093\093\093"
local b = table.concat({"x]]", "]y", "z"})
local c = string.char(93, 93, 93, 61)
local d = "a]" .. "]=]" .. "b"
return a, b, c, d
"#;
        let res = polish_luau_source_with_options(input, true);
        assert!(res.source.contains(r#"--[=[ "]]]" ]=]"#), "{}", res.source);
        assert!(
            res.source.contains(r#"--[=[ "x]]]yz" ]=]"#),
            "{}",
            res.source
        );
        assert!(res.source.contains(r#"--[=[ "]]]=" ]=]"#), "{}", res.source);
        assert!(
            res.source.contains(r#"--[==[ "a]]=]b" ]==]"#),
            "{}",
            res.source
        );

        // Every comment must run to the end of its line: nothing after it may be
        // re-read as code.
        let tokens = tokenize(&res.source);
        for tok in tokens
            .iter()
            .filter(|t| t.kind == lexer::TokenKind::Comment)
        {
            let rest = &res.source[tok.end..];
            let line_rest = rest.split('\n').next().unwrap_or("");
            assert!(
                line_rest.trim().is_empty(),
                "comment closed early, left {line_rest:?} in:\n{}",
                res.source
            );
        }

        // Leveled comments are recognised on the next pass, so nothing is added twice.
        let again = polish_luau_source_with_options(&res.source, true);
        assert_eq!(again.source, res.source);
    }

    #[test]
    fn block_comment_picks_a_bracket_level_absent_from_the_text() {
        assert_eq!(cleanup::block_comment("\"Hello\""), "--[[ \"Hello\" ]]");
        assert_eq!(cleanup::block_comment("]]]"), "--[=[ ]]] ]=]");
        assert_eq!(cleanup::block_comment("]] ]=]"), "--[==[ ]] ]=] ]==]");
        assert!(cleanup::starts_with_block_comment("  --[[ x ]]"));
        assert!(cleanup::starts_with_block_comment(" --[==[ x ]==]"));
        assert!(!cleanup::starts_with_block_comment(" -- [[ x"));
        assert!(!cleanup::starts_with_block_comment(" --[= x"));
    }

    #[test]
    fn strips_redundant_semicolons_safely_and_is_idempotent() {
        let input = r#"-- Decompiled with Potassium's decompiler.

local u1 = {};
local t = {
    a = 1;
    b = function()
        local x = if true then 1 else 2;
        return x; -- keep comment
    end;
};
local a = b;
(fn)();
f(); g();
return u1, t, a;
"#;
        let first = polish_luau_source(input);
        assert!(first.changed);
        // Statement-end semicolons removed (including before trailing comment & after if-expr)
        assert!(first.source.contains("local u1 = {}\n"), "{}", first.source);
        assert!(
            first.source.contains("local x = if true then 1 else 2\n"),
            "{}",
            first.source
        );
        assert!(
            first.source.contains("return x -- keep comment\n"),
            "{}",
            first.source
        );
        assert!(
            first.source.contains("return u1, t, a\n"),
            "{}",
            first.source
        );
        // Semicolons inside table constructors are preserved
        assert!(first.source.contains("a = 1;\n"), "{}", first.source);
        assert!(!first.source.contains("end;\n};\n"));
        assert!(first.source.contains("end;\n}\n"), "{}", first.source);
        // Semicolon before next-line `(` is preserved (avoids ambiguous Luau call syntax)
        assert!(
            first.source.contains("local a = b;\n(fn)()\n"),
            "{}",
            first.source
        );
        // Same-line statement separator is preserved while trailing `;` is removed
        assert!(first.source.contains("f(); g()\n"), "{}", first.source);

        let second = polish_luau_source(&first.source);
        assert!(!second.changed);
        assert_eq!(second.source, first.source);
    }

    #[test]
    fn dedupes_duplicate_service_aliases_with_safety_guards() {
        let input = r#"-- Decompiled with Potassium's decompiler.

local UserInputService = game:GetService("UserInputService");
local UserInputService2 = game:GetService("UserInputService");
local tbl = { UserInputService2 = "key", field = obj.UserInputService2 };
UserInputService.InputBegan:Connect(function()
    return UserInputService2:IsKeyDown(Enum.KeyCode.E);
end);
return tbl;
"#;
        let res = polish_luau_source(input);
        assert!(res.changed);
        assert!(
            !res.source.contains("local UserInputService2"),
            "{}",
            res.source
        );
        assert!(
            res.source
                .contains("return UserInputService:IsKeyDown(Enum.KeyCode.E)\n"),
            "{}",
            res.source
        );
        assert!(
            res.source.contains("UserInputService2 = \"key\""),
            "table key must stay: {}",
            res.source
        );
        assert!(
            res.source.contains("obj.UserInputService2"),
            "member access must stay: {}",
            res.source
        );
        let again = polish_luau_source(&res.source);
        assert!(!again.changed);

        // Negative: reassigned or shadowed duplicate must NOT be collapsed.
        let unsafe_cases = [
            "local RunService = game:GetService(\"RunService\")\nlocal RunService2 = game:GetService(\"RunService\")\nRunService2 = nil\nreturn RunService, RunService2\n",
            "local RunService = game:GetService(\"RunService\")\nlocal RunService2 = game:GetService(\"RunService\")\nlocal function f(RunService)\n    return RunService2\nend\nreturn f\n",
            "local RunService = game:GetService(\"RunService\")\nlocal RunService2 = game:GetService(\"RunService\") -- keep note\nreturn RunService, RunService2\n",
        ];
        for src in unsafe_cases {
            let out = polish_luau_source(src);
            assert!(
                out.source
                    .contains("local RunService2 = game:GetService(\"RunService\")"),
                "must preserve unsafe duplicate in:\n{src}\ngot:\n{}",
                out.source
            );
        }
    }

    #[test]
    fn recognizes_unnamed_upvalues_and_potassium_failure_stubs() {
        assert!(renamer::is_anonymous_var("UNNAMED_1501852298872"));
        assert!(!renamer::is_anonymous_var("UNNAMED_foo"));

        let closure_src = "-- Decompiled with Potassium's decompiler.\n\nUNNAMED_1501852294312(UNNAMED_1501852326472(UNNAMED_1501852272040));\n";
        let res = polish_luau_source(closure_src);
        assert_eq!(res.metrics.provenance, "native-potassium");
        assert_eq!(res.metrics.anon_local_decls, 3);
        assert!(res.metrics.readability_score < 100);
        assert!(
            res.source
                .ends_with("UNNAMED_1501852294312(UNNAMED_1501852326472(UNNAMED_1501852272040))\n")
        );

        let deser_fail = "-- Decompiled with Potassium's decompiler.\n\n-- Deserialization failed: \"Parsing Failure: Error { code: Tag }\"\n";
        let r1 = polish_luau_source(deser_fail);
        assert_eq!(r1.metrics.provenance, "missing-source");
        assert_eq!(r1.metrics.readability_score, 0);

        let decomp_fail = "-- Decompiled with Potassium's decompiler.\n\n-- Decompilation failed: called `Option::unwrap()` on a `None` value\n";
        let r2 = polish_luau_source(decomp_fail);
        assert_eq!(r2.metrics.provenance, "missing-source");
        assert_eq!(r2.metrics.readability_score, 0);

        // Real script mentioning "Deserialization failed" in code must NOT be misclassified.
        let real_script = "-- Decompiled with Potassium's decompiler.\n\nlocal msg = \"Deserialization failed\"\nreturn msg\n";
        let r3 = polish_luau_source(real_script);
        assert_eq!(r3.metrics.provenance, "native-potassium");
        assert!(r3.metrics.readability_score >= 90);
    }
}
