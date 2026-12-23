//! Faithful binary Luau bytecode parser (versions 3..=14, following `luau-lang/luau`).

use super::container::is_valid_luau_version;

#[derive(Debug, Clone)]
pub enum LuauConst {
    Nil,
    Bool(bool),
    Number(f64),
    Integer(i64),
    String(String),
    Import(Vec<String>),
    Table(Vec<String>),
    Closure(u32),
    Vector(f64, f64, f64),
    /// `LBC_CONSTANT_CLASS_SHAPE` (Luau Classes): class name and public member names.
    Class {
        name: String,
        members: Vec<String>,
    },
}

#[derive(Debug, Clone)]
pub struct LuauProto {
    pub index: usize,
    pub max_stack: u8,
    pub num_params: u8,
    pub nups: u8,
    pub is_vararg: u8,
    pub flags: u8,
    pub line_defined: u32,
    pub debug_name: Option<String>,
    pub instructions: Vec<u32>,
    pub constants: Vec<LuauConst>,
    pub child_protos: Vec<u32>,
    pub local_names: Vec<String>,
    pub upvalue_names: Vec<String>,
    /// Source line of each instruction (`lineinfo`, kept at `-g1`, Roblox's default);
    /// empty when the proto carries no line info.
    pub lines: Vec<u32>,
    /// Types from the per-function `typeinfo` block (typed or `--!native` scripts only).
    pub types: Option<ProtoTypes>,
}

/// Decoded `typeinfo` block (Compiler/src/BytecodeBuilder.cpp, `writeTypeInfo`).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct ProtoTypes {
    pub params: Vec<String>,
    pub upvalues: Vec<String>,
    pub locals: Vec<TypedLocal>,
}

/// A typed register live range: `reg` holds `ty` for pcs `start_pc..start_pc + len`.
#[derive(Debug, Clone, PartialEq)]
pub struct TypedLocal {
    pub ty: String,
    pub reg: u8,
    pub start_pc: u32,
    pub len: u32,
}

impl ProtoTypes {
    /// True when at least one slot is more specific than `any`.
    pub fn informative(&self) -> bool {
        self.params
            .iter()
            .chain(&self.upvalues)
            .chain(self.locals.iter().map(|l| &l.ty))
            .any(|t| t != "any")
    }
}

impl LuauProto {
    /// Source line of instruction `pc`, when the proto has line info.
    pub fn line_at(&self, pc: usize) -> Option<u32> {
        self.lines.get(pc).copied()
    }
}

const LBC_TYPE_FUNCTION: u8 = 5;
const LBC_TYPE_OPTIONAL_BIT: u8 = 0x80;
const LBC_TYPE_TAGGED_USERDATA_BASE: u8 = 64;

/// `LuauBytecodeType` tag to a Luau type name; bit 7 marks an optional type.
fn type_name(tag: u8, userdata: &[(u8, String)]) -> String {
    let base = tag & !LBC_TYPE_OPTIONAL_BIT;
    let name = match base {
        0 => "nil".to_owned(),
        1 => "boolean".to_owned(),
        2 => "number".to_owned(),
        3 => "string".to_owned(),
        4 => "table".to_owned(),
        5 => "function".to_owned(),
        6 => "thread".to_owned(),
        7 => "userdata".to_owned(),
        8 => "vector".to_owned(),
        9 => "buffer".to_owned(),
        10 => "integer".to_owned(),
        11 => "class".to_owned(),
        12 => "object".to_owned(),
        15 => "any".to_owned(),
        b if (LBC_TYPE_TAGGED_USERDATA_BASE..LBC_TYPE_TAGGED_USERDATA_BASE + 32).contains(&b) => {
            let idx = b - LBC_TYPE_TAGGED_USERDATA_BASE;
            userdata
                .iter()
                .find(|(i, _)| *i == idx)
                .map(|(_, n)| n.clone())
                .unwrap_or_else(|| "userdata".to_owned())
        }
        other => format!("t{other}"),
    };
    if tag & LBC_TYPE_OPTIONAL_BIT != 0 {
        format!("{name}?")
    } else {
        name
    }
}

/// Decode one typeinfo blob. `None` when it is empty or malformed: types are a hint,
/// so a bad block never fails the proto.
fn parse_typeinfo(blob: &[u8], types_version: u8, userdata: &[(u8, String)]) -> Option<ProtoTypes> {
    if blob.is_empty() {
        return None;
    }
    let mut info = ProtoTypes::default();
    let sig: &[u8];
    if types_version == 1 {
        sig = blob;
    } else {
        let mut r = Reader::new(blob);
        let size_func = r.read_varint().ok()? as usize;
        let size_ups = r.read_varint().ok()? as usize;
        let size_locals = r.read_varint().ok()? as usize;
        sig = r.read_bytes(size_func).ok()?;
        info.upvalues = r
            .read_bytes(size_ups)
            .ok()?
            .iter()
            .map(|&t| type_name(t, userdata))
            .collect();
        for _ in 0..size_locals.min(65536) {
            let ty = type_name(r.read_u8().ok()?, userdata);
            let reg = r.read_u8().ok()?;
            let start_pc = r.read_varint().ok()?;
            let len = r.read_varint().ok()?;
            info.locals.push(TypedLocal {
                ty,
                reg,
                start_pc,
                len,
            });
        }
    }
    if sig.len() >= 2 && sig[0] == LBC_TYPE_FUNCTION {
        let n = (sig[1] as usize).min(sig.len() - 2);
        info.params = sig[2..2 + n]
            .iter()
            .map(|&t| type_name(t, userdata))
            .collect();
    }
    Some(info)
}

/// Decode `lineinfo` (lvmload.cpp): per-instruction u8 deltas that wrap, plus one i32
/// absolute line per `2^linegaplog2` instructions; line(pc) = abs[pc >> gap] + delta[pc].
fn decode_lineinfo(deltas: &[u8], abs: &[u8], linegaplog2: usize) -> Vec<u32> {
    let mut offsets = Vec::with_capacity(deltas.len());
    let mut last = 0u8;
    for &d in deltas {
        last = last.wrapping_add(d);
        offsets.push(last);
    }
    let mut abs_lines = Vec::with_capacity(abs.len() / 4);
    let mut line = 0i32;
    for word in abs.chunks_exact(4) {
        line = line.wrapping_add(i32::from_le_bytes(word.try_into().unwrap()));
        abs_lines.push(line);
    }
    offsets
        .iter()
        .enumerate()
        .map(|(pc, &off)| {
            let base = abs_lines.get(pc >> linegaplog2).copied().unwrap_or(0);
            base.wrapping_add(off as i32).max(0) as u32
        })
        .collect()
}

#[derive(Debug, Clone)]
pub struct LuauChunk {
    pub version: u8,
    pub types_version: u8,
    pub strings: Vec<String>,
    /// Tagged userdata names from the header (types_version 3), e.g. a host's `Vector3`.
    pub userdata_types: Vec<(u8, String)>,
    pub protos: Vec<LuauProto>,
    pub main_proto: u32,
}

struct Reader<'a> {
    data: &'a [u8],
    pos: usize,
}

impl<'a> Reader<'a> {
    fn new(data: &'a [u8]) -> Self {
        Self { data, pos: 0 }
    }

    fn remaining(&self) -> usize {
        self.data.len().saturating_sub(self.pos)
    }

    fn read_u8(&mut self) -> Result<u8, String> {
        let b = *self
            .data
            .get(self.pos)
            .ok_or_else(|| format!("Unexpected EOF at byte {}", self.pos))?;
        self.pos += 1;
        Ok(b)
    }

    fn read_bytes(&mut self, n: usize) -> Result<&'a [u8], String> {
        let end = self
            .pos
            .checked_add(n)
            .ok_or_else(|| "Bytecode offset overflow".to_owned())?;
        if end > self.data.len() {
            return Err(format!("Unexpected EOF reading {n} bytes at {}", self.pos));
        }
        let slice = &self.data[self.pos..end];
        self.pos = end;
        Ok(slice)
    }

    fn read_u32(&mut self) -> Result<u32, String> {
        let b = self.read_bytes(4)?;
        Ok(u32::from_le_bytes(b.try_into().unwrap()))
    }

    fn read_i32(&mut self) -> Result<i32, String> {
        let b = self.read_bytes(4)?;
        Ok(i32::from_le_bytes(b.try_into().unwrap()))
    }

    fn read_i64(&mut self) -> Result<i64, String> {
        let b = self.read_bytes(8)?;
        Ok(i64::from_le_bytes(b.try_into().unwrap()))
    }

    fn read_f32(&mut self) -> Result<f32, String> {
        let b = self.read_bytes(4)?;
        Ok(f32::from_le_bytes(b.try_into().unwrap()))
    }

    fn read_f64(&mut self) -> Result<f64, String> {
        let b = self.read_bytes(8)?;
        Ok(f64::from_le_bytes(b.try_into().unwrap()))
    }

    fn read_varint(&mut self) -> Result<u32, String> {
        let mut result = 0u32;
        let mut shift = 0u32;
        for _ in 0..5 {
            let byte = self.read_u8()?;
            result |= ((byte & 0x7f) as u32) << shift;
            if (byte & 0x80) == 0 {
                return Ok(result);
            }
            shift += 7;
        }
        Err("Varint exceeds 5 bytes".to_owned())
    }
}

fn resolve_string(strings: &[String], idx: u32) -> Option<String> {
    if idx == 0 {
        None
    } else {
        strings.get((idx - 1) as usize).cloned()
    }
}

fn parse_single_proto(
    index: usize,
    version: u8,
    types_version: u8,
    strings: &[String],
    userdata: &[(u8, String)],
    r: &mut Reader<'_>,
) -> Result<LuauProto, String> {
    let max_stack = r.read_u8()?;
    let num_params = r.read_u8()?;
    let nups = r.read_u8()?;
    let is_vararg = r.read_u8()?;
    let flags = if version >= 4 { r.read_u8()? } else { 0 };

    let mut types = None;
    if version >= 4 && (1..=3).contains(&types_version) {
        let type_size = r.read_varint()? as usize;
        types = parse_typeinfo(r.read_bytes(type_size)?, types_version, userdata);
    }

    let size_code = r.read_varint()? as usize;
    if size_code > 4_000_000 {
        return Err(format!("Proto {index} instruction count too large"));
    }
    let mut instructions = Vec::with_capacity(size_code.min(65536));
    for _ in 0..size_code {
        instructions.push(r.read_u32()?);
    }

    let size_k = r.read_varint()? as usize;
    if size_k > 1_000_000 {
        return Err(format!("Proto {index} constant count too large"));
    }
    let mut constants = Vec::with_capacity(size_k.min(4096));
    for _ in 0..size_k {
        let tag = r.read_u8()?;
        let c = match tag {
            0 => LuauConst::Nil,
            1 => LuauConst::Bool(r.read_u8()? != 0),
            2 => LuauConst::Number(r.read_f64()?),
            3 => {
                let si = r.read_varint()?;
                LuauConst::String(
                    resolve_string(strings, si).unwrap_or_else(|| format!("<str#{si}>")),
                )
            }
            4 => {
                let iid = r.read_u32()?;
                let count = (iid >> 30) as usize;
                let mut parts = Vec::with_capacity(count);
                for shift in [20u32, 10u32, 0u32].into_iter().take(count) {
                    let ki = ((iid >> shift) & 0x3ff) as usize;
                    let part = match constants.get(ki) {
                        Some(LuauConst::String(s)) => s.clone(),
                        _ => format!("k{ki}"),
                    };
                    parts.push(part);
                }
                LuauConst::Import(parts)
            }
            5 => {
                let nkeys = r.read_varint()? as usize;
                let mut keys = Vec::with_capacity(nkeys.min(64));
                for _ in 0..nkeys {
                    let ki = r.read_varint()? as usize;
                    if keys.len() < 64
                        && let Some(LuauConst::String(s)) = constants.get(ki)
                    {
                        keys.push(s.clone());
                    }
                }
                LuauConst::Table(keys)
            }
            6 => LuauConst::Closure(r.read_varint()?),
            7 => {
                let x = r.read_f32()? as f64;
                let y = r.read_f32()? as f64;
                let z = r.read_f32()? as f64;
                let _w = r.read_f32()?;
                LuauConst::Vector(x, y, z)
            }
            8 => {
                // LBC_CONSTANT_TABLE_WITH_CONSTANTS (v7+)
                let nkeys = r.read_varint()? as usize;
                let mut keys = Vec::with_capacity(nkeys.min(64));
                for _ in 0..nkeys {
                    let ki = r.read_varint()? as usize;
                    let _val_idx = r.read_i32()?;
                    if keys.len() < 64
                        && let Some(LuauConst::String(s)) = constants.get(ki)
                    {
                        keys.push(s.clone());
                    }
                }
                LuauConst::Table(keys)
            }
            // LBC_CONSTANT_INTEGER_DEPRECATED (v8)
            9 => LuauConst::Integer(r.read_i64()?),
            10 => {
                // LBC_CONSTANT_CLASS_SHAPE (v10+, Luau Classes). Layout follows
                // BytecodeBuilder::writeClassShape / lvmload.cpp: class name constant,
                // u8 private field count, u8 private method count, varint property count,
                // varint method count, then one constant index per public property and
                // per public method (private members carry no name entry).
                let name_ki = r.read_varint()? as usize;
                let private_fields = r.read_u8()? as usize;
                let private_methods = r.read_u8()? as usize;
                let num_props = r.read_varint()? as usize;
                let num_methods = r.read_varint()? as usize;
                let named = num_props.saturating_sub(private_fields)
                    + num_methods.saturating_sub(private_methods);
                if named > 1_000_000 {
                    return Err(format!("Proto {index} class shape member count too large"));
                }
                let mut members = Vec::with_capacity(named.min(64));
                for _ in 0..named {
                    let ki = r.read_varint()? as usize;
                    if members.len() < 64
                        && let Some(LuauConst::String(s)) = constants.get(ki)
                    {
                        members.push(s.clone());
                    }
                }
                let name = match constants.get(name_ki) {
                    Some(LuauConst::String(s)) => s.clone(),
                    _ => format!("k{name_ki}"),
                };
                LuauConst::Class { name, members }
            }
            11 => {
                // LBC_CONSTANT_VECTORD (v13+): four little-endian f64 (x, y, z, w).
                let x = r.read_f64()?;
                let y = r.read_f64()?;
                let z = r.read_f64()?;
                let _w = r.read_f64()?;
                LuauConst::Vector(x, y, z)
            }
            other => {
                return Err(format!(
                    "Unknown Luau constant tag {other} in proto {index}"
                ));
            }
        };
        constants.push(c);
    }

    let size_p = r.read_varint()? as usize;
    let mut child_protos = Vec::with_capacity(size_p.min(1024));
    for _ in 0..size_p {
        child_protos.push(r.read_varint()?);
    }

    let line_defined = r.read_varint()?;
    let debug_name_idx = r.read_varint()?;
    let debug_name = resolve_string(strings, debug_name_idx);

    let mut lines = Vec::new();
    let has_lineinfo = r.read_u8()?;
    if has_lineinfo != 0 {
        let linegaplog2 = (r.read_u8()? as usize).min(24);
        let intervals = if size_code == 0 {
            0
        } else {
            ((size_code - 1) >> linegaplog2) + 1
        };
        let deltas = r.read_bytes(size_code)?;
        let abs = r.read_bytes(intervals * 4)?;
        lines = decode_lineinfo(deltas, abs, linegaplog2);
    }

    let mut local_names = Vec::new();
    let mut upvalue_names = Vec::new();
    let has_debuginfo = r.read_u8()?;
    if has_debuginfo != 0 {
        let nloc = r.read_varint()? as usize;
        for _ in 0..nloc {
            let name_idx = r.read_varint()?;
            let _startpc = r.read_varint()?;
            let _endpc = r.read_varint()?;
            let _reg = r.read_u8()?;
            if let Some(name) = resolve_string(strings, name_idx)
                && local_names.len() < 64
            {
                local_names.push(name);
            }
        }
        let nup = r.read_varint()? as usize;
        for _ in 0..nup {
            let name_idx = r.read_varint()?;
            if let Some(name) = resolve_string(strings, name_idx)
                && upvalue_names.len() < 64
            {
                upvalue_names.push(name);
            }
        }
    }

    // Luau v11+ appends a feedback vector after the debug info (lvmload.cpp). From v12
    // each proto is size-prefixed, so the caller skips this tail with the slice; v11 is
    // not, so the tail must be consumed here or the next proto starts at the wrong byte.
    if version == 11 {
        let slots = r.read_varint()? as usize;
        if slots > 4_000_000 {
            return Err(format!("Proto {index} feedback vector too large"));
        }
        for _ in 0..slots {
            match r.read_u8()? {
                // LFT_CALLTARGET (pc) and LFT_CONSTRUCT (shape) each carry one varint.
                0 | 1 => {
                    let _ = r.read_varint()?;
                }
                other => {
                    return Err(format!(
                        "Unknown Luau feedback slot type {other} in proto {index}"
                    ));
                }
            }
        }
    }

    Ok(LuauProto {
        index,
        max_stack,
        num_params,
        nups,
        is_vararg,
        flags,
        line_defined,
        debug_name,
        instructions,
        constants,
        child_protos,
        local_names,
        upvalue_names,
        lines,
        types,
    })
}

fn empty_proto(index: usize) -> LuauProto {
    LuauProto {
        index,
        max_stack: 0,
        num_params: 0,
        nups: 0,
        is_vararg: 0,
        flags: 0,
        line_defined: 0,
        debug_name: None,
        instructions: Vec::new(),
        constants: Vec::new(),
        child_protos: Vec::new(),
        local_names: Vec::new(),
        upvalue_names: Vec::new(),
        lines: Vec::new(),
        types: None,
    }
}

/// Parses a raw Luau bytecode chunk (versions 3..=14).
pub fn parse_chunk(data: &[u8]) -> Result<LuauChunk, String> {
    let mut r = Reader::new(data);
    let version = r.read_u8()?;
    if !is_valid_luau_version(version) {
        return Err(format!("Unsupported Luau bytecode version {version}"));
    }
    let types_version = if version >= 4 { r.read_u8()? } else { 0 };
    let string_count = r.read_varint()? as usize;
    if string_count > 2_000_000 {
        return Err("String table exceeds safety limit".to_owned());
    }
    let mut strings = Vec::with_capacity(string_count.min(16384));
    for _ in 0..string_count {
        let slen = r.read_varint()? as usize;
        let bytes = r.read_bytes(slen)?;
        strings.push(String::from_utf8_lossy(bytes).into_owned());
    }
    let mut userdata_types = Vec::new();
    if types_version == 3 {
        while r.remaining() > 0 {
            let idx = r.read_u8()?;
            if idx == 0 {
                break;
            }
            let name_ref = r.read_varint()?;
            if let Some(name) = resolve_string(&strings, name_ref) {
                userdata_types.push((idx - 1, name));
            }
        }
    }

    let proto_count = r.read_varint()? as usize;
    if proto_count > 500_000 {
        return Err("Proto count exceeds safety limit".to_owned());
    }
    let mut protos = Vec::with_capacity(proto_count.min(4096));
    for idx in 0..proto_count {
        if version >= 12 {
            // Luau v12+ prepends exact byte length for each serialized proto, allowing
            // resilient isolation even if a single proto carries an experimental tail.
            let proto_size = r.read_varint()? as usize;
            let slice = r.read_bytes(proto_size)?;
            let mut pr = Reader::new(slice);
            // A proto that fails to parse keeps its slot as an empty placeholder, so
            // closure constants, child proto ids and main_proto still index the right proto.
            let proto = parse_single_proto(
                idx,
                version,
                types_version,
                &strings,
                &userdata_types,
                &mut pr,
            )
            .unwrap_or_else(|_| empty_proto(idx));
            protos.push(proto);
        } else {
            let proto = parse_single_proto(
                idx,
                version,
                types_version,
                &strings,
                &userdata_types,
                &mut r,
            )?;
            protos.push(proto);
        }
    }
    let main_proto = if r.remaining() > 0 {
        r.read_varint().unwrap_or(0)
    } else {
        0
    };
    Ok(LuauChunk {
        version,
        types_version,
        strings,
        userdata_types,
        protos,
        main_proto,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn varint(out: &mut Vec<u8>, mut v: u32) {
        loop {
            let byte = (v & 0x7f) as u8;
            v >>= 7;
            if v == 0 {
                out.push(byte);
                return;
            }
            out.push(byte | 0x80);
        }
    }

    /// One proto body (no size prefix) with a single instruction and the given
    /// pre-encoded constant table entries.
    fn proto_bytes(version: u8, constants: &[Vec<u8>]) -> Vec<u8> {
        let tail = if version >= 11 { vec![0] } else { vec![] }; // empty feedback vector
        proto_bytes_with_tail(constants, &tail)
    }

    /// Same as `proto_bytes`, with `tail` (feedback vector, cost) written after debug info.
    fn proto_bytes_with_tail(constants: &[Vec<u8>], tail: &[u8]) -> Vec<u8> {
        let mut p = vec![2, 0, 0, 1]; // max_stack, num_params, nups, is_vararg
        p.push(0); // flags (v4+)
        varint(&mut p, 0); // typeinfo size (types_version 1..=3)
        varint(&mut p, 1); // size_code
        p.extend_from_slice(&0x0001_0016u32.to_le_bytes()); // RETURN-shaped word
        varint(&mut p, constants.len() as u32);
        for c in constants {
            p.extend_from_slice(c);
        }
        varint(&mut p, 0); // child protos
        varint(&mut p, 0); // line_defined
        varint(&mut p, 0); // debug name
        p.push(0); // no lineinfo
        p.push(0); // no debuginfo
        p.extend_from_slice(tail);
        p
    }

    fn chunk_bytes(version: u8, strings: &[&str], protos: &[Vec<u8>]) -> Vec<u8> {
        let mut b = vec![version, 3]; // version, types_version 3
        varint(&mut b, strings.len() as u32);
        for s in strings {
            varint(&mut b, s.len() as u32);
            b.extend_from_slice(s.as_bytes());
        }
        b.push(0); // userdata remapping terminator (types_version 3)
        varint(&mut b, protos.len() as u32);
        for p in protos {
            if version >= 12 {
                varint(&mut b, p.len() as u32);
            }
            b.extend_from_slice(p);
        }
        varint(&mut b, 0); // main proto
        b
    }

    fn k_string(idx: u32) -> Vec<u8> {
        let mut c = vec![3];
        varint(&mut c, idx);
        c
    }

    fn k_number(v: f64) -> Vec<u8> {
        let mut c = vec![2];
        c.extend_from_slice(&v.to_le_bytes());
        c
    }

    fn k_vectord(x: f64, y: f64, z: f64, w: f64) -> Vec<u8> {
        let mut c = vec![11];
        for v in [x, y, z, w] {
            c.extend_from_slice(&v.to_le_bytes());
        }
        c
    }

    /// class Point { x, y, #secret; function len(); private static helper }
    /// constants 0..=3 are the strings "Point", "x", "y", "len".
    fn k_class_shape() -> Vec<u8> {
        let mut c = vec![10];
        varint(&mut c, 0); // class name -> K0
        c.push(1); // private fields
        c.push(1); // private methods
        varint(&mut c, 3); // properties incl. private
        varint(&mut c, 2); // methods incl. private
        varint(&mut c, 1); // public property x
        varint(&mut c, 2); // public property y
        varint(&mut c, 3); // public method len
        c
    }

    #[test]
    fn tag_11_reads_double_precision_vector() {
        let big = 1.0e300; // not representable as f32
        let proto = proto_bytes(14, &[k_vectord(1.5, -2.25, big, 0.0), k_number(7.0)]);
        let chunk = parse_chunk(&chunk_bytes(14, &[], &[proto])).unwrap();
        assert_eq!(chunk.protos.len(), 1);
        let k = &chunk.protos[0].constants;
        assert_eq!(k.len(), 2);
        match k[0] {
            LuauConst::Vector(x, y, z) => {
                assert_eq!((x, y, z), (1.5, -2.25, big));
            }
            ref other => panic!("expected vector, got {other:?}"),
        }
        assert!(matches!(k[1], LuauConst::Number(n) if n == 7.0));
    }

    #[test]
    fn tag_10_reads_class_shape_and_stays_aligned() {
        let proto = proto_bytes(
            14,
            &[
                k_string(1),
                k_string(2),
                k_string(3),
                k_string(4),
                k_class_shape(),
                k_number(42.0),
            ],
        );
        let chunk = parse_chunk(&chunk_bytes(14, &["Point", "x", "y", "len"], &[proto])).unwrap();
        assert_eq!(chunk.protos.len(), 1);
        let k = &chunk.protos[0].constants;
        assert_eq!(k.len(), 6);
        match &k[4] {
            LuauConst::Class { name, members } => {
                assert_eq!(name, "Point");
                assert_eq!(members, &["x", "y", "len"]);
            }
            other => panic!("expected class shape, got {other:?}"),
        }
        assert!(matches!(k[5], LuauConst::Number(n) if n == 42.0));
    }

    #[test]
    fn class_shape_in_unprefixed_v10_chunk_keeps_next_proto() {
        // v10 protos have no size prefix, so a misread constant would corrupt
        // every proto after it.
        let first = proto_bytes(
            10,
            &[
                k_string(1),
                k_string(2),
                k_string(3),
                k_string(4),
                k_class_shape(),
            ],
        );
        let second = proto_bytes(10, &[k_number(3.0)]);
        let chunk = parse_chunk(&chunk_bytes(
            10,
            &["Point", "x", "y", "len"],
            &[first, second],
        ))
        .unwrap();
        assert_eq!(chunk.protos.len(), 2);
        assert!(matches!(
            chunk.protos[0].constants[4],
            LuauConst::Class { .. }
        ));
        assert!(matches!(chunk.protos[1].constants[0], LuauConst::Number(n) if n == 3.0));
    }

    #[test]
    fn v11_feedback_vector_is_skipped_before_next_proto() {
        // Two slots: LFT_CALLTARGET with pc 300 (two-byte varint), LFT_CONSTRUCT with shape 5.
        let mut tail = Vec::new();
        varint(&mut tail, 2);
        tail.push(0);
        varint(&mut tail, 300);
        tail.push(1);
        varint(&mut tail, 5);
        let first = proto_bytes_with_tail(&[k_number(1.0)], &tail);
        let second = proto_bytes(11, &[k_number(2.0)]);
        let chunk = parse_chunk(&chunk_bytes(11, &[], &[first, second])).unwrap();
        assert_eq!(chunk.protos.len(), 2);
        assert!(matches!(chunk.protos[0].constants[0], LuauConst::Number(n) if n == 1.0));
        assert!(matches!(chunk.protos[1].constants[0], LuauConst::Number(n) if n == 2.0));
    }

    #[test]
    fn failed_size_prefixed_proto_keeps_its_slot() {
        let good_a = proto_bytes(14, &[k_number(1.0)]);
        let bad = proto_bytes(14, &[vec![12]]); // unknown constant tag
        let good_b = proto_bytes(14, &[k_number(3.0)]);
        let chunk = parse_chunk(&chunk_bytes(14, &[], &[good_a, bad, good_b])).unwrap();
        assert_eq!(chunk.protos.len(), 3);
        let indices: Vec<usize> = chunk.protos.iter().map(|p| p.index).collect();
        assert_eq!(indices, [0, 1, 2]);
        assert!(chunk.protos[1].instructions.is_empty());
        assert!(chunk.protos[1].constants.is_empty());
        assert!(matches!(chunk.protos[2].constants[0], LuauConst::Number(n) if n == 3.0));
    }

    fn fixture(rel: &str) -> LuauChunk {
        let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("tests/fixtures")
            .join(rel);
        parse_chunk(&std::fs::read(path).unwrap()).unwrap()
    }

    fn distinct_lines(p: &LuauProto) -> Vec<u32> {
        let mut lines = p.lines.clone();
        lines.dedup();
        lines
    }

    #[test]
    fn lineinfo_maps_instructions_to_source_lines() {
        // bytecode-names/sample.luau at -g1: `clamp` spans lines 5-12, body on 6-11.
        let chunk = fixture("bytecode-names/sample-g1.bin");
        let clamp = chunk
            .protos
            .iter()
            .find(|p| p.debug_name.as_deref() == Some("clamp"))
            .unwrap();
        assert_eq!(clamp.lines.len(), clamp.instructions.len());
        assert_eq!(distinct_lines(clamp), [6, 7, 8, 9, 11]);
        let add = chunk
            .protos
            .iter()
            .find(|p| p.debug_name.as_deref() == Some("add"))
            .unwrap();
        assert_eq!(distinct_lines(add), [20, 21, 22, 23]);
        assert!(chunk.protos.iter().all(|p| !p.lines.is_empty()));
        // -g0 strips line info.
        let g0 = fixture("bytecode-names/sample-g0.bin");
        assert!(g0.protos.iter().all(|p| p.lines.is_empty()));
    }

    #[test]
    fn lineinfo_deltas_wrap_and_add_to_interval_base() {
        let abs = [10i32.to_le_bytes(), 290i32.to_le_bytes()].concat();
        // gap 1: pcs 0-1 use base 10, pcs 2-3 use base 10+290=300; the offsets run on
        // across intervals as one u8 sum, so 3+250 = 253.
        let lines = decode_lineinfo(&[0, 3, 0, 250], &abs, 1);
        assert_eq!(lines, [10, 13, 303, 553]);
        // u8 wrap: 200+100 = 44.
        let wrap = decode_lineinfo(&[0, 200, 100], &10i32.to_le_bytes(), 24);
        assert_eq!(wrap, [10, 210, 54]);
    }

    #[test]
    fn typeinfo_decodes_params_and_typed_locals() {
        // roundtrip/typed.luau at -t1: `local function add(a: number, b: number)` with
        // `local s: number`; `greet(p: Player?, msg: string)`.
        let chunk = fixture("roundtrip/typed.bin");
        let add = &chunk.protos[0];
        assert_eq!(add.debug_name.as_deref(), Some("add"));
        let t = add.types.as_ref().unwrap();
        assert_eq!(t.params, ["number", "number"]);
        assert_eq!(t.locals.len(), 1);
        assert_eq!((t.locals[0].ty.as_str(), t.locals[0].reg), ("number", 2));
        let greet = chunk.protos[1].types.as_ref().unwrap();
        assert_eq!(greet.params, ["userdata?", "string"]);
        // Untyped compile: no typeinfo block.
        let plain = fixture("bytecode-names/sample-g1.bin");
        assert!(plain.protos.iter().all(|p| p.types.is_none()));
    }

    #[test]
    fn userdata_type_names_come_from_the_header() {
        assert_eq!(
            type_name(64 | 0x80, &[(0, "Vector3".to_owned())]),
            "Vector3?"
        );
        assert_eq!(type_name(65, &[(0, "Vector3".to_owned())]), "userdata");
        assert_eq!(type_name(2, &[]), "number");
    }

    #[test]
    fn malformed_typeinfo_is_ignored_not_fatal() {
        assert_eq!(parse_typeinfo(&[9, 0, 0], 3, &[]), None);
    }

    #[test]
    fn unknown_constant_tag_is_an_error() {
        let proto = proto_bytes(10, &[vec![12]]);
        assert!(parse_chunk(&chunk_bytes(10, &[], &[proto])).is_err());
    }
}
