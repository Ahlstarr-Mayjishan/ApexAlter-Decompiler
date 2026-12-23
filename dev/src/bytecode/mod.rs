//! Pure-Rust Luau bytecode engine (versions 3..=14):
//! - `container`: `RSB1` (XXH32-scrambled & plain) + bare `Zstd` unpacking.
//! - `parser`: binary chunk & prototype parser.
//! - `opcodes`: opcode decoding, auto key detection (`203` vs `1`), and cross-proto symbolic call recovery.
//! - `cfg`: Binary Ninja / Ghidra-inspired Basic-Block Control-Flow Graph & MLIL lifter.
//! - `disasm`: Pass 4 Bytecode Intelligence, CFG MLIL & Disassembler Luau fallback.
//! - `analysis`: structured Bytecode Intelligence inspector (`--inspect-bytecode`).

pub mod analysis;
pub mod cfg;
pub mod container;
pub mod disasm;
pub mod hlil;
pub mod opcodes;
pub mod parser;

pub use analysis::{
    BytecodeReport, ObfuscationSignals, ProtoSummary, analyze_chunk, format_report_text,
    inspect_bytecode_bytes,
};
pub use cfg::{BasicBlock, ProtoCfg, build_proto_cfg, format_cfg_comments};
pub use container::{BytecodeContainer, is_valid_luau_version, normalize_bytecode, xxh32};
pub use disasm::render_disasm_fallback;
pub use hlil::{compute_dominators, detect_natural_loops, render_hlil_comments};
pub use opcodes::{detect_decode_key, reconstruct_static_links};
pub use parser::{LuauChunk, LuauConst, LuauProto, parse_chunk};

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn xxh32_matches_official_reference_vectors() {
        assert_eq!(xxh32(b"", 0), 0x02CC5D05);
        assert_eq!(xxh32(b"abc", 0), 0x32D153FF);
        assert_eq!(
            xxh32(b"Nobody inspects the spammish repetition", 0),
            0xE2293B2F
        );
    }

    #[test]
    fn unpacks_plain_rsb1_scrambled_rsb1_and_zstd() {
        let smoke_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/native-export-smoke/bytecode/smoke2.bin");
        let raw = std::fs::read(&smoke_path).unwrap();

        // 1) Raw passthrough
        let (norm, kind) = normalize_bytecode(&raw).unwrap();
        assert_eq!(kind, BytecodeContainer::Raw);
        assert_eq!(norm, raw);

        // 2) Bare Zstd
        let zstd_blob = zstd::bulk::compress(&raw, 1).unwrap();
        let (norm_z, kind_z) = normalize_bytecode(&zstd_blob).unwrap();
        assert_eq!(kind_z, BytecodeContainer::Zstd);
        assert_eq!(norm_z, raw);

        // 3) Plain RSB1
        let mut rsb1 = Vec::new();
        rsb1.extend_from_slice(container::RSB1_MAGIC);
        rsb1.extend_from_slice(&(raw.len() as u32).to_le_bytes());
        rsb1.extend_from_slice(&zstd_blob);
        let (norm_p, kind_p) = normalize_bytecode(&rsb1).unwrap();
        assert_eq!(kind_p, BytecodeContainer::Rsb1Plain);
        assert_eq!(norm_p, raw);

        // 4) XXH32-scrambled RSB1 (exact Roblox client format)
        let hash = xxh32(&rsb1, 42);
        let hash_bytes = hash.to_le_bytes();
        let mut scrambled = vec![0u8; rsb1.len()];
        for (i, &b) in rsb1.iter().enumerate() {
            let mask = hash_bytes[i & 3].wrapping_add((i as u8).wrapping_mul(41));
            scrambled[i] = b ^ mask;
        }
        let (norm_s, kind_s) = normalize_bytecode(&scrambled).unwrap();
        assert_eq!(kind_s, BytecodeContainer::Rsb1Scrambled);
        assert_eq!(norm_s, raw);
    }

    #[test]
    fn parses_real_luau_v14_fixture_and_renders_pass4_disasm() {
        let smoke_path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/native-export-smoke/bytecode/smoke2.bin");
        let raw = std::fs::read(&smoke_path).unwrap();
        let chunk = parse_chunk(&raw).unwrap();
        assert_eq!(chunk.version, 14);
        assert_eq!(chunk.types_version, 3);
        assert_eq!(chunk.protos.len(), 5);
        assert!(chunk.strings.contains(&"ipairs".to_owned()));
        assert!(chunk.strings.contains(&"print".to_owned()));

        let key = detect_decode_key(&chunk, true);
        let disasm =
            render_disasm_fallback(&chunk, BytecodeContainer::Raw, key, "simulated refusal");
        assert!(disasm.contains("--!nocheck"));
        assert!(disasm.contains("Pass 4 Disassembler"));
        assert!(disasm.contains("ipairs"));
        assert!(disasm.contains("proto#0"));
        assert!(disasm.contains("Lifted Control-Flow Graph (MLIL Basic Blocks)"));
        assert!(disasm.ends_with("return nil\n"));

        let main_cfg = build_proto_cfg(&chunk.protos[chunk.main_proto as usize], key, 64);
        assert!(main_cfg.block_count >= 1);
        assert!(main_cfg.blocks.iter().any(|b| !b.lifted_ops.is_empty()));
        let proto0_cfg = build_proto_cfg(&chunk.protos[0], key, 64);
        let hlil = render_hlil_comments(&proto0_cfg, 16);
        assert!(hlil.contains("HLIL proto#0"));
        assert!(hlil.contains("while "));
    }

    #[test]
    fn report_and_disasm_carry_source_lines_and_types() {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures/roundtrip/typed.bin");
        let report = inspect_bytecode_bytes(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!((report.lineinfo_protos, report.typed_protos), (3, 2));
        let add = &report.protos[0];
        assert_eq!(add.lines, Some([3, 4]));
        assert_eq!(add.param_types, ["number", "number"]);
        assert_eq!(add.local_types, ["r2: number @0+2"]);
        let text = format_report_text(&report);
        assert!(text.contains("proto#0 'add' line=2 lines=3-4 params=2 sig=(number, number)"));

        let chunk = parse_chunk(&std::fs::read(&path).unwrap()).unwrap();
        let disasm = render_disasm_fallback(&chunk, BytecodeContainer::Raw, 1, "test");
        assert!(disasm.contains("lines=3-4"), "{disasm}");
        assert!(
            disasm.contains("--     types: (number, number)"),
            "{disasm}"
        );
        assert!(disasm.contains("--     0000: L3 "), "{disasm}");
    }

    #[test]
    fn symbolic_register_tracker_reconstructs_remote_and_require_calls() {
        // Construct a synthetic Luau proto encoding:
        //   local RS = game:GetService("ReplicatedStorage")
        //   RS:WaitForChild("Events")["Equip"]:FireServer("Sword")
        //   local _ = require(script.Parent["Util"])
        let enc_abc = |op: u8, a: u8, b: u8, c: u8| -> u32 {
            (op as u32) | ((a as u32) << 8) | ((b as u32) << 16) | ((c as u32) << 24)
        };
        let enc_ad = |op: u8, a: u8, d: i16| -> u32 {
            (op as u32) | ((a as u32) << 8) | (((d as u16) as u32) << 16)
        };
        let constants = vec![
            LuauConst::Import(vec!["game".to_owned()]),        // 0
            LuauConst::String("GetService".to_owned()),        // 1
            LuauConst::String("ReplicatedStorage".to_owned()), // 2
            LuauConst::String("WaitForChild".to_owned()),      // 3
            LuauConst::String("Events".to_owned()),            // 4
            LuauConst::String("Equip".to_owned()),             // 5
            LuauConst::String("FireServer".to_owned()),        // 6
            LuauConst::String("Sword".to_owned()),             // 7
            LuauConst::Import(vec!["require".to_owned()]),     // 8
            LuauConst::Import(vec!["script".to_owned(), "Parent".to_owned()]), // 9
            LuauConst::String("Util".to_owned()),              // 10
        ];
        let instructions = vec![
            // R0 = game
            enc_ad(12, 0, 0),
            0,
            // NAMECALL R1, R0, "GetService" (aux=1)
            enc_abc(20, 1, 0, 0),
            1,
            // R3 = "ReplicatedStorage"
            enc_ad(5, 3, 2),
            // CALL R1, 3, 2 -> R1 = game:GetService("ReplicatedStorage")
            enc_abc(21, 1, 3, 2),
            // NAMECALL R2, R1, "WaitForChild" (aux=3)
            enc_abc(20, 2, 1, 0),
            3,
            // R4 = "Events"
            enc_ad(5, 4, 4),
            // CALL R2, 3, 2 -> R2 = RS:WaitForChild("Events")
            enc_abc(21, 2, 3, 2),
            // GETTABLEKS R2, R2, "Equip" (aux=5)
            enc_abc(15, 2, 2, 0),
            5,
            // NAMECALL R3, R2, "FireServer" (aux=6)
            enc_abc(20, 3, 2, 0),
            6,
            // R5 = "Sword"
            enc_ad(5, 5, 7),
            // CALL R3, 3, 1 -> emits FireServer("Sword")
            enc_abc(21, 3, 3, 1),
            // R0 = require
            enc_ad(12, 0, 8),
            0,
            // R1 = script.Parent
            enc_ad(12, 1, 9),
            0,
            // GETTABLEKS R1, R1, "Util" (aux=10)
            enc_abc(15, 1, 1, 0),
            10,
            // CALL R0, 2, 1 -> emits require(script.Parent["Util"])
            enc_abc(21, 0, 2, 1),
            // RETURN
            enc_abc(22, 0, 1, 0),
        ];
        let chunk = LuauChunk {
            version: 14,
            types_version: 3,
            userdata_types: vec![],
            strings: vec![],
            protos: vec![LuauProto {
                index: 0,
                max_stack: 16,
                num_params: 0,
                nups: 0,
                is_vararg: 0,
                flags: 0,
                line_defined: 1,
                debug_name: Some("main".to_owned()),
                instructions,
                constants,
                child_protos: vec![],
                local_names: vec![],
                upvalue_names: vec![],
                lines: vec![],
                types: None,
            }],
            main_proto: 0,
        };
        let stmts = reconstruct_static_links(&chunk, 1);
        assert!(
            stmts.iter().any(|s| s
                == "game:GetService(\"ReplicatedStorage\"):WaitForChild(\"Events\")[\"Equip\"]:FireServer(\"Sword\")"),
            "missing reconstructed FireServer call: {stmts:?}"
        );
        assert!(
            stmts
                .iter()
                .any(|s| s == "local _ = require(script.Parent[\"Util\"])"),
            "missing reconstructed require call: {stmts:?}"
        );
        let rendered = render_disasm_fallback(&chunk, BytecodeContainer::Raw, 1, "test");
        assert!(rendered.contains("if false then"));
        assert!(rendered.contains("FireServer(\"Sword\")"));
    }

    #[test]
    fn cross_proto_upvalue_capture_and_bytecode_inspector_report() {
        let enc_abc = |op: u8, a: u8, b: u8, c: u8| -> u32 {
            (op as u32) | ((a as u32) << 8) | ((b as u32) << 16) | ((c as u32) << 24)
        };
        let enc_ad = |op: u8, a: u8, d: i16| -> u32 {
            (op as u32) | ((a as u32) << 8) | (((d as u16) as u32) << 16)
        };
        // Parent proto#0 creates local remote = game:GetService("ReplicatedStorage")["NetFunc"],
        // assigns remote.OnClientInvoke = fn, and captures remote as upvalue 0 of child proto#1.
        let parent_constants = vec![
            LuauConst::Import(vec!["game".to_owned()]),        // 0
            LuauConst::String("GetService".to_owned()),        // 1
            LuauConst::String("ReplicatedStorage".to_owned()), // 2
            LuauConst::String("NetFunc".to_owned()),           // 3
            LuauConst::String("OnClientInvoke".to_owned()),    // 4
        ];
        let parent_insns = vec![
            enc_ad(12, 0, 0),     // R0 = game
            0,                    // aux
            enc_abc(20, 1, 0, 0), // NAMECALL R1, R0, "GetService"
            1,                    // aux
            enc_ad(5, 3, 2),      // R3 = "ReplicatedStorage"
            enc_abc(21, 1, 3, 2), // R1 = game:GetService("ReplicatedStorage")
            enc_abc(15, 2, 1, 0), // GETTABLEKS R2, R1, "NetFunc"
            3,                    // aux
            enc_ad(19, 3, 0),     // NEWCLOSURE R3, child_protos[0] (= proto#1)
            enc_abc(70, 1, 2, 0), // CAPTURE REF R2 -> child upval[0]
            enc_abc(16, 3, 2, 0), // SETTABLEKS R3, R2, "OnClientInvoke"
            4,                    // aux
            enc_abc(22, 0, 1, 0), // RETURN
        ];
        // Child proto#1 loads upval[0] (remote) and calls :InvokeServer("Ping")
        let child_constants = vec![
            LuauConst::String("InvokeServer".to_owned()), // 0
            LuauConst::String("Ping".to_owned()),         // 1
        ];
        let child_insns = vec![
            enc_abc(9, 0, 0, 0),  // GETUPVAL R0, upval[0]
            enc_abc(20, 1, 0, 0), // NAMECALL R1, R0, "InvokeServer"
            0,                    // aux
            enc_ad(5, 3, 1),      // R3 = "Ping"
            enc_abc(21, 1, 3, 1), // CALL
            enc_abc(22, 0, 1, 0), // RETURN
        ];
        let chunk = LuauChunk {
            version: 14,
            types_version: 3,
            userdata_types: vec![],
            strings: vec![
                "ReplicatedStorage".to_owned(),
                "OnClientInvoke".to_owned(),
                "InvokeServer".to_owned(),
            ],
            protos: vec![
                LuauProto {
                    index: 0,
                    max_stack: 8,
                    num_params: 0,
                    nups: 0,
                    is_vararg: 0,
                    flags: 0,
                    line_defined: 1,
                    debug_name: Some("main".to_owned()),
                    instructions: parent_insns,
                    constants: parent_constants,
                    child_protos: vec![1],
                    local_names: vec![],
                    upvalue_names: vec![],
                    lines: vec![],
                    types: None,
                },
                LuauProto {
                    index: 1,
                    max_stack: 8,
                    num_params: 0,
                    nups: 1,
                    is_vararg: 0,
                    flags: 0,
                    line_defined: 10,
                    debug_name: Some("callback".to_owned()),
                    instructions: child_insns,
                    constants: child_constants,
                    child_protos: vec![],
                    local_names: vec![],
                    upvalue_names: vec![],
                    lines: vec![],
                    types: None,
                },
            ],
            main_proto: 0,
        };
        let report = analyze_chunk(&chunk, BytecodeContainer::Raw, 1);
        assert!(
            report.reconstructed_links.iter().any(|s| s
                == "game:GetService(\"ReplicatedStorage\")[\"NetFunc\"].OnClientInvoke = function() end"),
            "missing OnClientInvoke callback: {:?}",
            report.reconstructed_links
        );
        assert!(
            report.reconstructed_links.iter().any(|s| s
                == "game:GetService(\"ReplicatedStorage\")[\"NetFunc\"]:InvokeServer(\"Ping\")"),
            "missing upvalue-captured InvokeServer call: {:?}",
            report.reconstructed_links
        );
        let text = format_report_text(&report);
        assert!(text.contains("Reconstructed Static Links"));
        assert!(text.contains("proto#1 'callback'"));
    }
}
