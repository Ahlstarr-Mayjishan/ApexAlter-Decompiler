//! Non-destructive readability annotations (e.g. `string.char(...)` decoding comments)
//! and source quality / provenance metrics.

use super::lexer::{Token, TokenKind};
use serde::Serialize;

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct SourceQualityMetrics {
    pub provenance: String,
    pub total_lines: usize,
    pub anon_local_decls: usize,
    pub renamed_count: usize,
    pub decoded_string_chars: usize,
    pub readability_score: u8,
}

/// Wraps `body` in a Luau block comment whose long-bracket level does not occur
/// inside `body`, so decoded text such as `]]` or `]]]` cannot close the comment
/// early and turn the rest of the line into code. Plain `--[[ ... ]]` is kept
/// whenever it is safe, so ordinary annotations look the same as before.
pub(crate) fn block_comment(body: &str) -> String {
    let mut level = 0usize;
    while body.contains(&format!("]{}]", "=".repeat(level))) {
        level += 1;
    }
    let eq = "=".repeat(level);
    format!("--[{eq}[ {body} ]{eq}]")
}

/// True when `trailing` (the text right after a token) already starts with a
/// block comment of any long-bracket level (`--[[`, `--[=[`, `--[==[`, ...).
/// Keeps the annotation passes idempotent for leveled comments too.
pub(crate) fn starts_with_block_comment(trailing: &str) -> bool {
    trailing
        .trim_start()
        .strip_prefix("--[")
        .is_some_and(|rest| rest.trim_start_matches('=').starts_with('['))
}

pub(crate) fn floor_char_boundary(src: &str, max_bytes: usize) -> usize {
    let mut end = max_bytes.min(src.len());
    while end > 0 && !src.is_char_boundary(end) {
        end -= 1;
    }
    end
}

/// O(N) precomputed newline index with O(log N) byte-offset -> 1-based line lookup.
/// Prevents O(N^2) line scans on multi-megabyte generated/obfuscated Luau scripts.
pub(crate) struct LineIndex {
    newlines: Vec<usize>,
}

impl LineIndex {
    pub(crate) fn from_source(src: &str) -> Self {
        let newlines = src
            .as_bytes()
            .iter()
            .enumerate()
            .filter_map(|(idx, &b)| (b == b'\n').then_some(idx))
            .collect();
        Self { newlines }
    }

    #[inline]
    pub(crate) fn line_of(&self, byte_offset: usize) -> usize {
        self.newlines.partition_point(|&nl| nl < byte_offset) + 1
    }
}

/// True when `src` consists solely of leading comments/blank lines and one of those
/// leading comments carries a decompiler failure banner (such as Potassium's 3-line
/// `-- Decompiled with Potassium's decompiler.\n\n-- Deserialization failed: ...` or
/// `-- Decompilation failed: ...`). Real scripts that merely mention those strings
/// inside Luau code are never flagged.
pub fn is_decompile_failure_stub(src: &str) -> bool {
    const FAILURE_MARKERS: &[&str] = &[
        "deserialization failed",
        "decompilation failed",
        "failed to decompile",
        "decompiler error",
        "empty bytecode",
        "source unavailable in export",
        "decompile failed",
        "https://lua.expert/",
    ];
    let mut saw_failure = false;
    let mut inspected_lines = 0usize;
    for raw_line in src.lines() {
        let trimmed = raw_line.trim();
        if trimmed.is_empty() {
            continue;
        }
        if let Some(comment) = trimmed.strip_prefix("--") {
            inspected_lines += 1;
            if inspected_lines <= 12 {
                let lower = comment.to_ascii_lowercase();
                if FAILURE_MARKERS.iter().any(|m| lower.contains(m)) {
                    saw_failure = true;
                }
            }
            continue;
        }
        // Real Luau code follows the leading comments -> not a failure stub.
        return false;
    }
    saw_failure
}

/// Detect which decompiler or source origin produced a Luau file.
pub fn detect_provenance(src: &str) -> &'static str {
    if src.trim().is_empty() || is_decompile_failure_stub(src) {
        return "missing-source";
    }
    let head = &src[..floor_char_boundary(src, 600)];
    if head.contains("Pass 4 Disassembler")
        || head.contains("Potassium Bytecode Intelligence Fallback")
    {
        "pass4-bytecode-disasm"
    } else if head.contains("Decompiled with Fission") {
        "fission"
    } else if head.contains("Decompiled with Tovek") || head.contains("Tovek") {
        "tovek"
    } else if head.contains("Decompiled with Potassium") {
        "native-potassium"
    } else if head.contains("Decompiled with Medal") {
        "medal"
    } else if head.contains("Decompiled with Konstant") {
        "konstant"
    } else if head.contains("Decompiled with Oracle") {
        "oracle"
    } else if head.contains("Source unavailable in export") || head.contains("DECOMPILE FAILED") {
        "missing-source"
    } else if head.contains("-- Decompiled") {
        "external-decompiler"
    } else {
        "clean-or-studio"
    }
}

/// True when an `if` keyword preceded by `prev_sig` (with innermost container `in_table`)
/// starts a Luau `if ... then ... else ...` expression (which has no closing `end`).
pub(crate) fn is_luau_if_expr(prev_sig: Option<&str>, in_table: bool) -> bool {
    match prev_sig {
        Some(
            "=" | "+=" | "-=" | "*=" | "/=" | "//=" | "%=" | "^=" | "..=" | "(" | "[" | "{" | ","
            | "return" | "and" | "or" | "not" | "+" | "-" | "*" | "/" | "//" | "%" | "^" | ".."
            | "==" | "~=" | "<" | "<=" | ">" | ">=",
        ) => true,
        Some(";") if in_table => true,
        _ => false,
    }
}

/// Remove redundant statement-terminating semicolons (`;`) emitted by decompilers such
/// as Potassium, while preserving every syntactically meaningful semicolon:
/// - semicolons directly inside table constructors (`{ a = 1; b = 2 }`),
/// - semicolons separating multiple statements on the same line (`f(); g()`),
/// - semicolons before a next-line `(` where removing `;` could trigger Luau's
///   ambiguous call syntax (`local a = b;\n(fn)()`).
pub fn strip_redundant_semicolons(src: &str, tokens: &[Token]) -> (String, usize) {
    let mut stack: Vec<u8> = Vec::new();
    let mut pending_do = 0usize;
    let mut prev_sig: Option<&str> = None;
    let mut drop_ranges: Vec<(usize, usize)> = Vec::new();

    for (idx, tok) in tokens.iter().enumerate() {
        if matches!(tok.kind, TokenKind::Whitespace | TokenKind::Comment) {
            continue;
        }
        let s = tok.slice(src);
        match tok.kind {
            TokenKind::Punct => match s {
                "{" => stack.push(b'{'),
                "(" => stack.push(b'('),
                "[" => stack.push(b'['),
                "}" | ")" | "]" => {
                    let want = match s {
                        "}" => b'{',
                        ")" => b'(',
                        _ => b'[',
                    };
                    if stack.contains(&want) {
                        while let Some(top) = stack.pop() {
                            if top == want {
                                break;
                            }
                        }
                    }
                }
                ";" if stack.last() != Some(&b'{') => {
                    // Check what follows this `;` before the next significant token:
                    // must reach a newline (or EOF) with only horizontal whitespace
                    // and at most line/block comments in between, AND the next
                    // significant token (if any) must not be `(`.
                    let mut j = idx + 1;
                    let mut saw_newline = false;
                    let mut next_sig: Option<&str> = None;
                    while j < tokens.len() {
                        let nt = &tokens[j];
                        match nt.kind {
                            TokenKind::Whitespace => {
                                if nt.slice(src).contains('\n') {
                                    saw_newline = true;
                                }
                                j += 1;
                            }
                            TokenKind::Comment => {
                                if nt.slice(src).contains('\n') {
                                    saw_newline = true;
                                }
                                j += 1;
                            }
                            _ => {
                                next_sig = Some(nt.slice(src));
                                break;
                            }
                        }
                    }
                    let at_eof = next_sig.is_none();
                    if (saw_newline || at_eof) && next_sig != Some("(") {
                        drop_ranges.push((tok.start, tok.end));
                    }
                }
                _ => {}
            },
            TokenKind::Keyword => match s {
                "function" | "repeat" => stack.push(b'B'),
                "if" => {
                    if !is_luau_if_expr(prev_sig, stack.last() == Some(&b'{')) {
                        stack.push(b'B');
                    }
                }
                "while" | "for" => {
                    stack.push(b'B');
                    pending_do += 1;
                }
                "do" => {
                    if pending_do > 0 {
                        pending_do -= 1;
                    } else {
                        stack.push(b'B');
                    }
                }
                "end" | "until" if stack.contains(&b'B') => {
                    while let Some(top) = stack.pop() {
                        if top == b'B' {
                            break;
                        }
                    }
                }
                _ => {}
            },
            _ => {}
        }
        prev_sig = Some(s);
    }

    if drop_ranges.is_empty() {
        return (src.to_owned(), 0);
    }

    let count = drop_ranges.len();
    let mut out = String::with_capacity(src.len());
    let mut cursor = 0usize;
    for (start, end) in drop_ranges {
        out.push_str(&src[cursor..start]);
        cursor = end;
    }
    out.push_str(&src[cursor..]);
    (out, count)
}

/// Annotate pure numeric `string.char(72, 101, 108, 108, 111)` expressions with a
/// non-destructive inline comment `string.char(...) --[[ "Hello" ]]` when the decoded
/// payload is 3..=96 printable ASCII characters and no annotation is already present.
pub fn annotate_string_char_calls(src: &str, tokens: &[Token]) -> (String, usize) {
    let sig: Vec<usize> = tokens
        .iter()
        .enumerate()
        .filter(|(_, t)| !matches!(t.kind, TokenKind::Whitespace | TokenKind::Comment))
        .map(|(i, _)| i)
        .collect();

    let mut insertions: Vec<(usize, String)> = Vec::new();
    let mut i = 0usize;
    while i + 5 < sig.len() {
        let t0 = tokens[sig[i]].slice(src);
        let t1 = tokens[sig[i + 1]].slice(src);
        let t2 = tokens[sig[i + 2]].slice(src);
        let t3 = tokens[sig[i + 3]].slice(src);
        if t0 == "string" && t1 == "." && t2 == "char" && t3 == "(" {
            let mut p = i + 4;
            let mut bytes = Vec::new();
            let mut valid = true;
            while p < sig.len() {
                let tok = &tokens[sig[p]];
                let s = tok.slice(src);
                if s == ")" {
                    break;
                }
                if tok.kind == TokenKind::Number {
                    if let Ok(v) = s.parse::<u16>()
                        && (32..=126).contains(&v)
                    {
                        bytes.push(v as u8);
                    } else {
                        valid = false;
                        break;
                    }
                    p += 1;
                    if p < sig.len() && tokens[sig[p]].slice(src) == "," {
                        p += 1;
                    }
                } else {
                    valid = false;
                    break;
                }
            }
            if valid
                && p < sig.len()
                && tokens[sig[p]].slice(src) == ")"
                && bytes.len() >= 3
                && bytes.len() <= 96
            {
                let close_end = tokens[sig[p]].end;
                let trailing = &src[close_end..floor_char_boundary(src, close_end + 12)];
                if !starts_with_block_comment(trailing) {
                    let decoded = String::from_utf8_lossy(&bytes).replace('"', "\\\"");
                    insertions.push((
                        close_end,
                        format!(" {}", block_comment(&format!("\"{decoded}\""))),
                    ));
                }
                i = p + 1;
                continue;
            }
        }
        i += 1;
    }

    if insertions.is_empty() {
        return (src.to_owned(), 0);
    }

    let count = insertions.len();
    let mut out = String::with_capacity(src.len() + count * 24);
    let mut cursor = 0usize;
    for (pos, snippet) in insertions {
        out.push_str(&src[cursor..pos]);
        out.push_str(&snippet);
        cursor = pos;
    }
    out.push_str(&src[cursor..]);
    (out, count)
}

pub fn compute_readability_score(
    provenance: &str,
    total_lines: usize,
    remaining_anon_locals: usize,
) -> u8 {
    if provenance == "missing-source" {
        return 0;
    }
    if provenance == "pass4-bytecode-disasm" {
        return 35;
    }
    if total_lines == 0 {
        return 0;
    }
    let density = (remaining_anon_locals as f64) / ((total_lines as f64).max(10.0) / 10.0);
    let penalty = (density * 14.0).min(55.0);
    (100.0 - penalty).round().clamp(30.0, 100.0) as u8
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::decompile_polish::deobf::detect_obfuscation_fingerprint;

    #[test]
    fn fission_header_marks_provenance() {
        let src = format!("{}print(1)\n", crate::tovek::fission::FISSION_HEADER);
        assert_eq!(detect_provenance(&src), "fission");
    }

    #[test]
    fn handles_multibyte_utf8_across_slice_boundaries() {
        let mut src = "-- ".to_owned();
        src.push_str(&"a".repeat(596));
        src.push('\u{e31}'); // 3-byte Thai mark straddling byte 600
        src.push_str(&"b".repeat(1397));
        src.push('\u{1f525}'); // 4-byte emoji straddling byte 2000
        src.push_str("\nreturn string.char(65, 66, 67) .. \"ไทย\"\n");

        assert_eq!(detect_provenance(&src), "clean-or-studio");
        let fp = detect_obfuscation_fingerprint(&src);
        assert!(!fp.detected);
    }
}
