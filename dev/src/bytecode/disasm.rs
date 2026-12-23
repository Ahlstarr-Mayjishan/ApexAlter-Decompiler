//! Pass 4 Bytecode Intelligence & Disassembler Luau renderer.

use super::cfg::{build_proto_cfg, format_cfg_comments};
use super::container::BytecodeContainer;
use super::hlil::render_hlil_comments;
use super::opcodes::{
    OPCODE_NAMES, decode_opcode, op_has_aux, reconstruct_static_links, sanitize_comment_line,
};
use super::parser::{LuauChunk, LuauConst};
use std::collections::{BTreeMap, BTreeSet};
use std::fmt::Write as _;

/// Pass 4 Fallback: Generates a valid, AI-readable Luau Bytecode Intelligence & Disassembly file
/// when every external decompiler refuses the bytecode.
pub fn render_disasm_fallback(
    chunk: &LuauChunk,
    container: BytecodeContainer,
    decode_key: u16,
    failure_reason: &str,
) -> String {
    let mut out = String::with_capacity(4096);
    let total_insns: usize = chunk.protos.iter().map(|p| p.instructions.len()).sum();

    let _ = writeln!(out, "--!nocheck");
    let _ = writeln!(
        out,
        "-- [Potassium Bytecode Intelligence Fallback — Pass 4 Disassembler]"
    );
    let _ = writeln!(
        out,
        "-- Decompiler refusal: {}",
        sanitize_comment_line(failure_reason, 220)
    );
    let _ = writeln!(
        out,
        "-- Bytecode: v{} (types v{}), container={}, key={}, protos={}, main=proto#{}, insns={}, strings={}",
        chunk.version,
        chunk.types_version,
        container.as_str(),
        decode_key,
        chunk.protos.len(),
        chunk.main_proto,
        total_insns,
        chunk.strings.len()
    );

    // Aggregate imports, Roblox services, asset IDs, and notable strings.
    let mut imports = BTreeSet::new();
    let mut asset_ids = BTreeSet::new();
    let mut services = BTreeSet::new();
    let mut remote_hints = BTreeSet::new();
    let mut table_schemas: BTreeMap<String, usize> = BTreeMap::new();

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

    for s in &chunk.strings {
        if s.contains("rbxassetid://") || s.contains("http://") || s.contains("https://") {
            asset_ids.insert(sanitize_comment_line(s, 96));
        }
        if KNOWN_SERVICES.contains(&s.as_str()) {
            services.insert(s.as_str());
        }
        if REMOTE_KEYWORDS.contains(&s.as_str())
            || (s.len() <= 48 && (s.ends_with("Event") || s.ends_with("Remote")))
        {
            remote_hints.insert(sanitize_comment_line(s, 64));
        }
    }

    for proto in &chunk.protos {
        for c in &proto.constants {
            match c {
                LuauConst::Import(parts) if !parts.is_empty() => {
                    imports.insert(parts.join("."));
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
    }

    if !services.is_empty() {
        let _ = writeln!(out, "--");
        let _ = writeln!(
            out,
            "-- Services referenced ({}): {}",
            services.len(),
            services.into_iter().collect::<Vec<_>>().join(", ")
        );
    }
    if !remote_hints.is_empty() {
        let _ = writeln!(
            out,
            "-- Remote/Event hints ({}): {}",
            remote_hints.len(),
            remote_hints
                .iter()
                .take(40)
                .cloned()
                .collect::<Vec<_>>()
                .join(", ")
        );
    }
    if !imports.is_empty() {
        let _ = writeln!(
            out,
            "-- Global imports ({}): {}",
            imports.len(),
            imports
                .iter()
                .take(60)
                .cloned()
                .collect::<Vec<_>>()
                .join(", ")
        );
    }
    if !asset_ids.is_empty() {
        let _ = writeln!(out, "-- Asset/URL literals ({}):", asset_ids.len());
        for a in asset_ids.iter().take(30) {
            let _ = writeln!(out, "--   {a}");
        }
    }
    if !table_schemas.is_empty() {
        let _ = writeln!(
            out,
            "-- Table templates ({} unique shapes):",
            table_schemas.len()
        );
        for (shape, cnt) in table_schemas.iter().take(20) {
            let _ = writeln!(out, "--   [{cnt}x] {{{shape}}}");
        }
    }

    // Readable string constants preview (skipping huge binary blobs).
    let printable_strings: Vec<String> = chunk
        .strings
        .iter()
        .filter(|s| !s.is_empty() && s.len() <= 96 && !s.chars().any(|c| c.is_control()))
        .take(120)
        .map(|s| sanitize_comment_line(s, 80))
        .collect();
    if !printable_strings.is_empty() {
        let _ = writeln!(out, "--");
        let _ = writeln!(
            out,
            "-- String constants ({} shown / {} total): {}",
            printable_strings.len(),
            chunk.strings.len(),
            printable_strings.join(" | ")
        );
    }

    // Prototype map & compact disassembly for up to 32 protos.
    let _ = writeln!(out, "--");
    let _ = writeln!(
        out,
        "-- Prototypes ({} shown / {} total):",
        chunk.protos.len().min(32),
        chunk.protos.len()
    );
    for proto in chunk.protos.iter().take(32) {
        let name = proto.debug_name.as_deref().unwrap_or("<anonymous>");
        let native_tag = if (proto.flags & 0x01) != 0 {
            " @native"
        } else {
            ""
        };
        let main_tag = if proto.index == chunk.main_proto as usize {
            " [MAIN]"
        } else {
            ""
        };
        let _ = writeln!(
            out,
            "--   proto#{} `{}`{}{} line={}{} params={} nups={} stack={} insns={} consts={}",
            proto.index,
            sanitize_comment_line(name, 48),
            native_tag,
            main_tag,
            proto.line_defined,
            super::analysis::proto_line_span(proto)
                .map(|[lo, hi]| format!(" lines={lo}-{hi}"))
                .unwrap_or_default(),
            proto.num_params,
            proto.nups,
            proto.max_stack,
            proto.instructions.len(),
            proto.constants.len()
        );
        if let Some(t) = proto.types.as_ref().filter(|t| t.informative()) {
            let _ = writeln!(
                out,
                "--     types: ({}) upvalues ({})",
                t.params
                    .iter()
                    .map(|s| sanitize_comment_line(s, 24))
                    .collect::<Vec<_>>()
                    .join(", "),
                t.upvalues
                    .iter()
                    .map(|s| sanitize_comment_line(s, 24))
                    .collect::<Vec<_>>()
                    .join(", ")
            );
        }
        if !proto.local_names.is_empty() {
            let _ = writeln!(
                out,
                "--     locals: {}",
                proto
                    .local_names
                    .iter()
                    .take(16)
                    .map(|s| sanitize_comment_line(s, 24))
                    .collect::<Vec<_>>()
                    .join(", ")
            );
        }
        if !proto.upvalue_names.is_empty() {
            let _ = writeln!(
                out,
                "--     upvalues: {}",
                proto
                    .upvalue_names
                    .iter()
                    .take(16)
                    .map(|s| sanitize_comment_line(s, 24))
                    .collect::<Vec<_>>()
                    .join(", ")
            );
        }
        // Emit compact decoded disassembly for first 24 instructions of each shown proto.
        let mut pc = 0usize;
        let mut emitted = 0usize;
        while pc < proto.instructions.len() && emitted < 24 {
            let word = proto.instructions[pc];
            let op = decode_opcode(word, decode_key);
            let op_name = OPCODE_NAMES.get(op as usize).copied().unwrap_or("OP_UNK");
            let a = (word >> 8) & 0xff;
            let b = (word >> 16) & 0xff;
            let c = (word >> 24) & 0xff;
            let d = (word >> 16) as i16;
            let has_aux = op_has_aux(op) && pc + 1 < proto.instructions.len();
            let aux_str = if has_aux {
                let aux = proto.instructions[pc + 1];
                let k_hint = match op {
                    12 => match proto.constants.get(d as usize) {
                        Some(LuauConst::Import(parts)) => format!(" ; {}", parts.join(".")),
                        _ => String::new(),
                    },
                    7 | 8 | 15 | 16 | 20 => match proto.constants.get(aux as usize) {
                        Some(LuauConst::String(s)) => {
                            format!(" ; \"{}\"", sanitize_comment_line(s, 36))
                        }
                        _ => String::new(),
                    },
                    _ => String::new(),
                };
                format!(" aux=0x{aux:08x}{k_hint}")
            } else {
                String::new()
            };
            let line = proto
                .line_at(pc)
                .map(|l| format!(" L{l}"))
                .unwrap_or_default();
            let _ = writeln!(
                out,
                "--     {pc:04}:{line} {op_name:<14} A={a} B={b} C={c} D={d}{aux_str}"
            );
            pc += if has_aux { 2 } else { 1 };
            emitted += 1;
        }
    }

    // Lifted CFG & MLIL blocks for main + key protos (Binary Ninja / Ghidra-inspired).
    let _ = writeln!(out, "--");
    let _ = writeln!(out, "-- Lifted Control-Flow Graph (MLIL Basic Blocks):");
    let mut cfg_targets: Vec<usize> = Vec::new();
    if (chunk.main_proto as usize) < chunk.protos.len() {
        cfg_targets.push(chunk.main_proto as usize);
    }
    for proto in &chunk.protos {
        if cfg_targets.len() >= 6 {
            break;
        }
        if !cfg_targets.contains(&proto.index) && proto.instructions.len() >= 4 {
            cfg_targets.push(proto.index);
        }
    }
    for idx in cfg_targets {
        let cfg = build_proto_cfg(&chunk.protos[idx], decode_key, 24);
        out.push_str(&render_hlil_comments(&cfg, 16));
        out.push_str(&format_cfg_comments(&cfg, 12));
    }

    let reconstructed = reconstruct_static_links(chunk, decode_key);
    if !reconstructed.is_empty() {
        let _ = writeln!(out, "--");
        let _ = writeln!(
            out,
            "-- Reconstructed static calls ({} — symbolic bytecode recovery, non-executing):",
            reconstructed.len()
        );
        let _ = writeln!(out, "if false then");
        for stmt in &reconstructed {
            let _ = writeln!(out, "\t{stmt}");
        }
        let _ = writeln!(out, "end");
    }

    let _ = writeln!(out, "return nil");
    out
}
