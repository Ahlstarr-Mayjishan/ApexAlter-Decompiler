//! Structured Luau bytecode intelligence analyzer (`--inspect-bytecode`).
//!
//! Extracts prototype hierarchy, upvalue counts, global imports, table schemas,
//! reconstructed static links, and obfuscation/stripping indicators directly from
//! raw, Zstd, or RSB1 Luau bytecode without requiring any external decompiler.

use super::container::{BytecodeContainer, normalize_bytecode};
use super::opcodes::{
    decode_opcode, detect_decode_key, op_has_aux, reconstruct_static_links, sanitize_comment_line,
};
use super::parser::{LuauChunk, LuauConst, parse_chunk};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;

const KNOWN_SERVICES: &[&str] = &[
    "ReplicatedStorage",
    "Players",
    "Workspace",
    "RunService",
    "UserInputService",
    "ContextActionService",
    "TweenService",
    "CollectionService",
    "SoundService",
    "Debris",
    "HttpService",
    "MarketplaceService",
    "TeleportService",
    "DataStoreService",
    "ProximityPromptService",
    "Lighting",
    "StarterGui",
    "StarterPlayer",
    "PhysicsService",
    "PathfindingService",
    "TextChatService",
    "GuiService",
    "ServerStorage",
    "ServerScriptService",
    "ReplicatedFirst",
];

const REMOTE_KEYWORDS: &[&str] = &[
    "FireServer",
    "InvokeServer",
    "FireClient",
    "FireAllClients",
    "OnClientEvent",
    "OnServerEvent",
    "OnClientInvoke",
    "OnServerInvoke",
];

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ProtoSummary {
    pub index: usize,
    pub debug_name: Option<String>,
    pub line_defined: u32,
    pub num_params: u8,
    pub is_vararg: bool,
    pub nups: u8,
    pub max_stack: u8,
    pub instruction_count: usize,
    pub child_protos: Vec<u32>,
    pub local_names: Vec<String>,
    pub upvalue_names: Vec<String>,
    pub imports: Vec<String>,
    pub notable_strings: Vec<String>,
    /// First and last source line of the function's code (lineinfo); absent without it.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub lines: Option<[u32; 2]>,
    /// Parameter, upvalue and typed-local types from typeinfo (typed or `--!native` only).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub param_types: Vec<String>,
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub upvalue_types: Vec<String>,
    /// `r<reg>: <type> @<startpc>+<len>` for each typed register range.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub local_types: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ObfuscationSignals {
    pub stripped_debug_names: bool,
    pub high_jump_density: bool,
    pub jump_ratio: f64,
    pub uses_bit32_or_buffer: bool,
    pub large_constant_pool: bool,
    pub suspected_vm_or_dispatcher: bool,
    pub notes: Vec<String>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BytecodeReport {
    pub version: u8,
    pub types_version: u8,
    pub container: String,
    pub decode_key: u16,
    pub main_proto: u32,
    pub proto_count: usize,
    pub total_instructions: usize,
    pub string_count: usize,
    pub services: Vec<String>,
    pub imports: Vec<String>,
    pub remote_hints: Vec<String>,
    pub asset_ids: Vec<String>,
    pub table_schemas: BTreeMap<String, usize>,
    pub reconstructed_links: Vec<String>,
    pub obfuscation: ObfuscationSignals,
    /// Protos whose code maps to source lines, and protos with a typeinfo block that
    /// says more than `any`.
    pub lineinfo_protos: usize,
    pub typed_protos: usize,
    pub protos: Vec<ProtoSummary>,
}

/// Normalize, parse, auto-detect key, and produce a full structured [`BytecodeReport`].
pub fn inspect_bytecode_bytes(raw: &[u8]) -> Result<BytecodeReport, String> {
    let (normalized, container) = normalize_bytecode(raw)?;
    let chunk = parse_chunk(&normalized)?;
    let decode_key = detect_decode_key(&chunk, true);
    Ok(analyze_chunk(&chunk, container, decode_key))
}

/// Produce a structured [`BytecodeReport`] from an already parsed [`LuauChunk`].
pub fn analyze_chunk(
    chunk: &LuauChunk,
    container: BytecodeContainer,
    decode_key: u16,
) -> BytecodeReport {
    let total_instructions: usize = chunk.protos.iter().map(|p| p.instructions.len()).sum();
    let mut services = BTreeSet::new();
    let mut imports = BTreeSet::new();
    let mut remote_hints = BTreeSet::new();
    let mut asset_ids = BTreeSet::new();
    let mut table_schemas: BTreeMap<String, usize> = BTreeMap::new();

    for s in &chunk.strings {
        if s.contains("rbxassetid://") || s.contains("http://") || s.contains("https://") {
            asset_ids.insert(sanitize_comment_line(s, 96));
        }
        if KNOWN_SERVICES.contains(&s.as_str()) {
            services.insert(s.clone());
        }
        if REMOTE_KEYWORDS.contains(&s.as_str())
            || (s.len() <= 48 && (s.ends_with("Event") || s.ends_with("Remote")))
        {
            remote_hints.insert(sanitize_comment_line(s, 64));
        }
    }

    let mut total_ops = 0usize;
    let mut total_jumps = 0usize;
    let mut named_protos = 0usize;
    let mut uses_bit32_or_buffer = false;
    let mut total_constants = 0usize;
    let mut max_proto_insns = 0usize;
    let mut protos_out = Vec::with_capacity(chunk.protos.len());

    for proto in &chunk.protos {
        if proto.debug_name.is_some() {
            named_protos += 1;
        }
        total_constants += proto.constants.len();
        max_proto_insns = max_proto_insns.max(proto.instructions.len());

        let mut proto_imports = BTreeSet::new();
        let mut proto_strings = BTreeSet::new();
        for c in &proto.constants {
            match c {
                LuauConst::Import(parts) if !parts.is_empty() => {
                    let joined = parts.join(".");
                    if parts[0] == "bit32" || parts[0] == "buffer" {
                        uses_bit32_or_buffer = true;
                    }
                    imports.insert(joined.clone());
                    proto_imports.insert(joined);
                }
                LuauConst::String(s) => {
                    if !s.is_empty() && s.len() <= 64 && proto_strings.len() < 24 {
                        proto_strings.insert(sanitize_comment_line(s, 64));
                    }
                }
                LuauConst::Table(keys) if !keys.is_empty() => {
                    let key_sig = keys
                        .iter()
                        .take(8)
                        .map(|k| sanitize_comment_line(k, 24))
                        .collect::<Vec<_>>()
                        .join(", ");
                    *table_schemas.entry(key_sig).or_insert(0) += 1;
                }
                _ => {}
            }
        }

        let mut pc = 0usize;
        while pc < proto.instructions.len() {
            let op = decode_opcode(proto.instructions[pc], decode_key);
            total_ops += 1;
            if matches!(op, 23..=32 | 67 | 77..=80) {
                total_jumps += 1;
            }
            pc += if op_has_aux(op) && pc + 1 < proto.instructions.len() {
                2
            } else {
                1
            };
        }

        protos_out.push(ProtoSummary {
            index: proto.index,
            debug_name: proto.debug_name.clone(),
            line_defined: proto.line_defined,
            num_params: proto.num_params,
            is_vararg: proto.is_vararg != 0,
            nups: proto.nups,
            max_stack: proto.max_stack,
            instruction_count: proto.instructions.len(),
            child_protos: proto.child_protos.clone(),
            local_names: proto.local_names.clone(),
            upvalue_names: proto.upvalue_names.clone(),
            imports: proto_imports.into_iter().collect(),
            notable_strings: proto_strings.into_iter().collect(),
            lines: proto_line_span(proto),
            param_types: proto
                .types
                .as_ref()
                .map(|t| t.params.clone())
                .unwrap_or_default(),
            upvalue_types: proto
                .types
                .as_ref()
                .map(|t| t.upvalues.clone())
                .unwrap_or_default(),
            local_types: proto
                .types
                .as_ref()
                .map(|t| {
                    t.locals
                        .iter()
                        .map(|l| format!("r{}: {} @{}+{}", l.reg, l.ty, l.start_pc, l.len))
                        .collect()
                })
                .unwrap_or_default(),
        });
    }

    let jump_ratio = if total_ops > 0 {
        (total_jumps as f64) / (total_ops as f64)
    } else {
        0.0
    };
    let stripped_debug_names = chunk.protos.len() >= 3 && named_protos == 0;
    let high_jump_density = total_ops >= 80 && jump_ratio >= 0.24;
    let large_constant_pool = total_constants >= 512 || chunk.strings.len() >= 512;
    let suspected_vm_or_dispatcher =
        high_jump_density && (uses_bit32_or_buffer || max_proto_insns >= 4000);

    let mut notes = Vec::new();
    if stripped_debug_names {
        notes.push(
            "All proto debug names stripped (typical of release or obfuscated builds)".into(),
        );
    }
    if high_jump_density {
        notes.push(format!(
            "High branch/jump density ({:.1}% of ops) — possible state machine or control-flow flattening",
            jump_ratio * 100.0
        ));
    }
    if uses_bit32_or_buffer {
        notes.push(
            "Imports bit32/buffer primitives (binary codec, crypto, or VM dispatcher)".into(),
        );
    }
    if suspected_vm_or_dispatcher {
        notes.push("Matches VM/dispatcher signature — consider Tovek Pass 2b (--allow-certified-dispatcher) or Pass 4 symbolic links".into());
    }

    let reconstructed_links = reconstruct_static_links(chunk, decode_key);

    BytecodeReport {
        version: chunk.version,
        types_version: chunk.types_version,
        container: container.as_str().to_owned(),
        decode_key,
        main_proto: chunk.main_proto,
        proto_count: chunk.protos.len(),
        total_instructions,
        string_count: chunk.strings.len(),
        services: services.into_iter().collect(),
        imports: imports.into_iter().collect(),
        remote_hints: remote_hints.into_iter().collect(),
        asset_ids: asset_ids.into_iter().collect(),
        table_schemas,
        reconstructed_links,
        obfuscation: ObfuscationSignals {
            stripped_debug_names,
            high_jump_density,
            jump_ratio: (jump_ratio * 10_000.0).round() / 10_000.0,
            uses_bit32_or_buffer,
            large_constant_pool,
            suspected_vm_or_dispatcher,
            notes,
        },
        lineinfo_protos: chunk.protos.iter().filter(|p| !p.lines.is_empty()).count(),
        typed_protos: chunk
            .protos
            .iter()
            .filter(|p| p.types.as_ref().is_some_and(|t| t.informative()))
            .count(),
        protos: protos_out,
    }
}

/// Smallest and largest source line of a proto's code.
pub(crate) fn proto_line_span(proto: &super::parser::LuauProto) -> Option<[u32; 2]> {
    let lo = proto.lines.iter().min()?;
    let hi = proto.lines.iter().max()?;
    Some([*lo, *hi])
}

/// Format a [`BytecodeReport`] as concise human/AI-readable text.
pub fn format_report_text(report: &BytecodeReport) -> String {
    let mut out = String::with_capacity(2048);
    let _ = writeln!(
        out,
        "Luau Bytecode v{} (types v{}) | container={} | decode_key={} | protos={} (main=#{}) | insns={} | strings={}",
        report.version,
        report.types_version,
        report.container,
        report.decode_key,
        report.proto_count,
        report.main_proto,
        report.total_instructions,
        report.string_count
    );
    if !report.services.is_empty() {
        let _ = writeln!(
            out,
            "Services ({}): {}",
            report.services.len(),
            report.services.join(", ")
        );
    }
    if !report.remote_hints.is_empty() {
        let _ = writeln!(
            out,
            "Remote/Event Hints ({}): {}",
            report.remote_hints.len(),
            report.remote_hints.join(", ")
        );
    }
    if !report.imports.is_empty() {
        let _ = writeln!(
            out,
            "Imports ({}): {}",
            report.imports.len(),
            report
                .imports
                .iter()
                .take(30)
                .cloned()
                .collect::<Vec<_>>()
                .join(", ")
        );
    }
    if !report.reconstructed_links.is_empty() {
        let _ = writeln!(
            out,
            "Reconstructed Static Links ({}):",
            report.reconstructed_links.len()
        );
        for link in &report.reconstructed_links {
            let _ = writeln!(out, "  - {link}");
        }
    }
    if !report.obfuscation.notes.is_empty() {
        let _ = writeln!(out, "Diagnostics / Obfuscation Signals:");
        for note in &report.obfuscation.notes {
            let _ = writeln!(out, "  * {note}");
        }
    }
    let _ = writeln!(
        out,
        "Protos ({}): {} with source lines, {} with typeinfo",
        report.protos.len(),
        report.lineinfo_protos,
        report.typed_protos
    );
    for p in report.protos.iter().take(40) {
        let name = p.debug_name.as_deref().unwrap_or("<anonymous>");
        let span = p
            .lines
            .map(|[lo, hi]| format!(" lines={lo}-{hi}"))
            .unwrap_or_default();
        let sig = if p.param_types.is_empty() {
            String::new()
        } else {
            format!(" sig=({})", p.param_types.join(", "))
        };
        let _ = writeln!(
            out,
            "  proto#{} '{}' line={}{} params={}{}{} nups={} stack={} insns={} children={:?}",
            p.index,
            name,
            p.line_defined,
            span,
            p.num_params,
            if p.is_vararg { "+" } else { "" },
            sig,
            p.nups,
            p.max_stack,
            p.instruction_count,
            p.child_protos
        );
    }
    out
}
