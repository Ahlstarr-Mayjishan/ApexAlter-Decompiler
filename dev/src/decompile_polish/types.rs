//! Hex-Rays / Binary Ninja-inspired backward usage-driven parameter type & shape inference.
//!
//! Decompiled Luau strips parameter types (`function CreateButton(u4, p5, p6, p7)`).
//! This pass inspects how each untyped parameter is used inside its function body
//! (field accesses `p5.ID`, arithmetic `p5.Tokens > 0`, Roblox methods `p7:WaitForChild`,
//! Remote methods `p6:FireServer`, table calls `table.insert(p1, ...)`) and infers
//! concise, deterministic Luau type/shape annotations without altering runtime code.

use super::cleanup::LineIndex;
use super::lexer::{Token, TokenKind, unquote_simple_string};
use super::roblox_api::{api, base};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet, HashMap};

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InferredParam {
    pub name: String,
    pub inferred_type: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InferredFunctionSig {
    pub name: String,
    pub line: usize,
    pub params: Vec<InferredParam>,
    /// At least one parameter type comes from the Roblox API (a `signal:Connect` callback).
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub from_api: bool,
}

#[derive(Default)]
struct ParamEvidence {
    fields: BTreeSet<String>,
    numeric: bool,
    string_like: bool,
    instance_like: bool,
    remote_event: bool,
    remote_func: bool,
    table_list: bool,
    callable: bool,
    /// `type(p)` / `typeof(p)` in the body: the function expects more than one type.
    type_tested: bool,
}

impl ParamEvidence {
    fn to_type_string(&self) -> Option<String> {
        if self.type_tested {
            return None;
        }
        if self.remote_event {
            return Some("RemoteEvent".to_owned());
        }
        if self.remote_func {
            return Some("RemoteFunction".to_owned());
        }
        if self.instance_like && self.fields.is_empty() {
            return Some("Instance".to_owned());
        }
        if !self.fields.is_empty() {
            let fields: Vec<String> = self.fields.iter().take(6).cloned().collect();
            let more = if self.fields.len() > 6 { ", ..." } else { "" };
            let prefix = if self.instance_like {
                "Instance & "
            } else {
                ""
            };
            return Some(format!("{prefix}{{ {}{more} }}", fields.join(", ")));
        }
        if self.table_list {
            return Some("{ any }".to_owned());
        }
        if self.callable {
            return Some("(...any) -> ...any".to_owned());
        }
        if self.string_like && !self.numeric {
            return Some("string".to_owned());
        }
        if self.numeric && !self.string_like {
            return Some("number".to_owned());
        }
        None
    }
}

const INSTANCE_METHODS: &[&str] = &[
    "WaitForChild",
    "FindFirstChild",
    "FindFirstChildOfClass",
    "FindFirstChildWhichIsA",
    "GetChildren",
    "GetDescendants",
    "IsA",
    "IsDescendantOf",
    "Clone",
    "Destroy",
    "GetAttribute",
    "SetAttribute",
    "GetAttributeChangedSignal",
    "GetPropertyChangedSignal",
];

const STRING_METHODS: &[&str] = &[
    "sub", "gsub", "match", "gmatch", "find", "lower", "upper", "split", "format",
];

/// Infer parameter types/shapes for untyped functions across a Luau source string.
pub fn infer_function_signatures(src: &str, tokens: &[Token]) -> Vec<InferredFunctionSig> {
    infer_types(src, tokens).0
}

/// Parameter types (usage evidence, and Roblox API types for `signal:Connect` callbacks)
/// plus API-typed `local` declarations.
pub fn infer_types(src: &str, tokens: &[Token]) -> (Vec<InferredFunctionSig>, Vec<InferredLocal>) {
    let api_types = infer_api_types(src, tokens);
    let line_index = LineIndex::from_source(src);
    let sig: Vec<usize> = tokens
        .iter()
        .enumerate()
        .filter(|(_, t)| !matches!(t.kind, TokenKind::Whitespace | TokenKind::Comment))
        .map(|(i, _)| i)
        .collect();

    let s = |pos: usize| -> Option<&str> { sig.get(pos).map(|&idx| tokens[idx].slice(src)) };
    let k = |pos: usize| -> Option<TokenKind> { sig.get(pos).map(|&idx| tokens[idx].kind) };

    let mut results = Vec::new();
    let mut i = 0usize;
    while i < sig.len() && results.len() < 80 {
        if s(i) != Some("function") {
            i += 1;
            continue;
        }
        let fn_line = line_index.line_of(tokens[sig[i]].start);
        let api_params = api_types.callback_params.get(&sig[i]);
        // Optional function name before `(`
        let mut p = i + 1;
        let mut fn_name = String::new();
        while p < sig.len() && s(p) != Some("(") {
            if let Some(part) = s(p) {
                fn_name.push_str(part);
            }
            p += 1;
        }
        if s(p) != Some("(") {
            i += 1;
            continue;
        }
        if fn_name.is_empty() {
            fn_name = format!("<anon@{fn_line}>");
        }
        // Collect untyped parameter names
        p += 1;
        let mut params: Vec<String> = Vec::new();
        let mut paren_depth = 1i32;
        while p < sig.len() && paren_depth > 0 {
            match s(p) {
                Some("(") => paren_depth += 1,
                Some(")") => paren_depth -= 1,
                _ => {
                    if paren_depth == 1 && k(p) == Some(TokenKind::Ident) {
                        let pname = s(p).unwrap().to_owned();
                        let next_is_typed = s(p + 1) == Some(":");
                        if !next_is_typed && pname != "self" {
                            params.push(pname);
                        }
                        if next_is_typed {
                            // Skip type annotation up to `,` or `)` at depth 1
                            p += 2;
                            while p < sig.len() {
                                match s(p) {
                                    Some("(" | "{" | "<") => paren_depth += 1,
                                    Some(")" | "}" | ">") => {
                                        if paren_depth == 1 && s(p) == Some(")") {
                                            break;
                                        }
                                        paren_depth -= 1;
                                    }
                                    Some(",") if paren_depth == 1 => break,
                                    _ => {}
                                }
                                p += 1;
                            }
                            continue;
                        }
                    }
                }
            }
            p += 1;
        }

        if params.is_empty() {
            i = p;
            continue;
        }

        // Find matching `end` for this function body (bounded scan for speed)
        let body_start = p;
        let mut block_depth = 1i32;
        let mut body_end = body_start;
        let limit = (body_start + 900).min(sig.len());
        while body_end < limit && block_depth > 0 {
            match s(body_end) {
                Some("function" | "if" | "for" | "while" | "repeat") => block_depth += 1,
                Some("do") => {
                    // Only standalone `do` opens a new block (not `for ... do` or `while ... do`)
                    let prev = if body_end > body_start {
                        s(body_end - 1)
                    } else {
                        None
                    };
                    if matches!(prev, Some(";" | "then" | "else" | "do" | "end") | None) {
                        block_depth += 1;
                    }
                }
                Some("end" | "until") => block_depth -= 1,
                _ => {}
            }
            body_end += 1;
        }

        let mut ev_map: BTreeMap<String, ParamEvidence> = params
            .iter()
            .map(|n| (n.clone(), ParamEvidence::default()))
            .collect();

        // Scan body usages for backward type constraints
        for pos in body_start..body_end {
            if k(pos) != Some(TokenKind::Ident) {
                continue;
            }
            let ident = s(pos).unwrap();
            let Some(ev) = ev_map.get_mut(ident) else {
                continue;
            };
            let prev = if pos > body_start { s(pos - 1) } else { None };
            if matches!(prev, Some("." | ":")) {
                continue;
            }
            let next = s(pos + 1);
            let next2 = s(pos + 2);

            // `.Parent = param` -> Instance
            if pos >= body_start + 3
                && prev == Some("=")
                && s(pos - 2) == Some("Parent")
                && s(pos - 3) == Some(".")
            {
                ev.instance_like = true;
            }

            // `pairs(param)` / `ipairs(param)` / `table.insert(param, ...)`
            // (`#param` is intentionally excluded: `#s` is equally common on strings.)
            if prev == Some("(") && pos >= body_start + 2 {
                match s(pos - 2) {
                    Some("pairs" | "ipairs" | "unpack") => ev.table_list = true,
                    Some("type" | "typeof") => ev.type_tested = true,
                    Some("insert" | "remove" | "sort" | "find" | "clear" | "clone" | "freeze")
                        if pos >= body_start + 4 && s(pos - 4) == Some("table") =>
                    {
                        ev.table_list = true;
                    }
                    _ => {}
                }
            }

            // Arithmetic / string concat neighbors
            if matches!(
                prev,
                Some("+" | "-" | "*" | "/" | "%" | "^" | "<" | ">" | "<=" | ">=")
            ) || matches!(
                next,
                Some("+" | "-" | "*" | "/" | "%" | "^" | "<" | ">" | "<=" | ">=")
            ) {
                ev.numeric = true;
            }
            if prev == Some("..") || next == Some("..") {
                ev.string_like = true;
            }

            match next {
                Some(".") => {
                    if k(pos + 2) == Some(TokenKind::Ident)
                        && let Some(field) = next2
                    {
                        ev.fields.insert(field.to_owned());
                    }
                }
                Some(":") => {
                    if let Some(method) = next2 {
                        if matches!(method, "FireServer" | "FireClient" | "FireAllClients") {
                            ev.remote_event = true;
                        } else if matches!(method, "InvokeServer" | "InvokeClient") {
                            ev.remote_func = true;
                        } else if INSTANCE_METHODS.contains(&method) {
                            ev.instance_like = true;
                        } else if STRING_METHODS.contains(&method) {
                            ev.string_like = true;
                        }
                    }
                }
                Some("(") => {
                    ev.callable = true;
                }
                _ => {}
            }
        }

        let mut from_api = false;
        let inferred_params: Vec<InferredParam> = params
            .into_iter()
            .filter_map(|pname| {
                let api_ty = api_params
                    .and_then(|ps| ps.iter().find(|(n, _)| *n == pname))
                    .map(|(_, t)| t.clone());
                from_api |= api_ty.is_some();
                api_ty
                    .or_else(|| ev_map.get(&pname).and_then(ParamEvidence::to_type_string))
                    .map(|ty| InferredParam {
                        name: pname,
                        inferred_type: ty,
                    })
            })
            .collect();

        if !inferred_params.is_empty() {
            results.push(InferredFunctionSig {
                name: fn_name,
                line: fn_line,
                params: inferred_params,
                from_api,
            });
        }
        i = body_start;
    }
    (results, api_types.locals)
}

// ---------------------------------------------------------------------------------------
// Forward, evidence-based types from the Roblox API (`roblox_api.txt`).
//
// A local gets a type only when its whole initializer is a chain the API types end to end:
// `game:GetService("Players")`, `Instance.new("Part")`, `x:FindFirstChildOfClass("Humanoid")`,
// a property or method of a known class, or `signal:Wait()`. A callback passed to
// `signal:Connect` gets the event's parameter types. Anything else (a child looked up by
// name, a table field, an operator) stays untyped.
// ---------------------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct InferredLocal {
    pub name: String,
    pub line: usize,
    pub inferred_type: String,
}

#[derive(Debug, Clone, PartialEq)]
enum ApiTy {
    Name(String),
    Signal(Vec<&'static str>),
}

impl ApiTy {
    fn display(&self) -> String {
        match self {
            ApiTy::Name(n) => n.clone(),
            ApiTy::Signal(_) => "RBXScriptSignal".to_owned(),
        }
    }
}

struct Binding {
    name: String,
    ty: ApiTy,
    from: usize,
    to: usize,
}

/// Types found by the API pass: callback parameter types keyed by the token index of the
/// callback's `function` keyword, and typed `local` declarations.
#[derive(Default)]
pub(crate) struct ApiTypes {
    pub(crate) callback_params: BTreeMap<usize, Vec<(String, String)>>,
    pub(crate) locals: Vec<InferredLocal>,
}

const BINARY_OPS: &[&str] = &[
    "+", "-", "*", "/", "//", "%", "^", "..", "==", "~=", "<", ">", "<=", ">=", "and", "or", ",",
    "(", "[", "{", "::",
];

struct Pass<'a> {
    src: &'a str,
    tokens: &'a [Token],
    sig: Vec<usize>,
    env: Vec<Binding>,
}

impl<'a> Pass<'a> {
    fn s(&self, pos: usize) -> Option<&'a str> {
        self.sig.get(pos).map(|&i| self.tokens[i].slice(self.src))
    }

    fn kind(&self, pos: usize) -> Option<TokenKind> {
        self.sig.get(pos).map(|&i| self.tokens[i].kind)
    }

    fn string_arg(&self, pos: usize) -> Option<String> {
        if self.kind(pos) == Some(TokenKind::String) {
            unquote_simple_string(self.s(pos)?)
        } else {
            None
        }
    }

    /// Position after the `)` that closes the `(` at `open`.
    fn close_paren(&self, open: usize) -> Option<usize> {
        let mut depth = 0i32;
        let mut p = open;
        while p < self.sig.len() {
            match self.s(p) {
                Some("(") => depth += 1,
                Some(")") => {
                    depth -= 1;
                    if depth == 0 {
                        return Some(p + 1);
                    }
                }
                _ => {}
            }
            p += 1;
        }
        None
    }

    fn lookup(&self, name: &str, pos: usize) -> Option<ApiTy> {
        self.env
            .iter()
            .rev()
            .find(|b| b.name == name && b.from <= pos && pos < b.to)
            .map(|b| b.ty.clone())
    }

    /// Type of the primary expression starting at `pos`, and where it ends. With `stop`,
    /// returns the type reached at that position instead of the end.
    fn expr(&self, pos: usize, stop: Option<usize>) -> Option<(ApiTy, usize)> {
        let api = api();
        let name = self.s(pos)?;
        if self.kind(pos) != Some(TokenKind::Ident) {
            return None;
        }
        let (mut cur, mut p) = match name {
            "game" => (ApiTy::Name("DataModel".to_owned()), pos + 1),
            "workspace" | "Workspace" => (ApiTy::Name("Workspace".to_owned()), pos + 1),
            "script" => (ApiTy::Name("LuaSourceContainer".to_owned()), pos + 1),
            "Instance"
                if self.s(pos + 1) == Some(".")
                    && self.s(pos + 2) == Some("new")
                    && self.s(pos + 3) == Some("(")
                    && self.s(pos + 5) == Some(")") =>
            {
                let class = self.string_arg(pos + 4)?;
                if !api.is_class(&class) {
                    return None;
                }
                (ApiTy::Name(class), pos + 6)
            }
            _ => (self.lookup(name, pos)?, pos + 1),
        };
        loop {
            if Some(p) == stop {
                return Some((cur, p));
            }
            match self.s(p) {
                Some(".") if self.kind(p + 1) == Some(TokenKind::Ident) => {
                    let ApiTy::Name(cls) = &cur else { return None };
                    let member = self.s(p + 1)?;
                    if cls == "DataModel" && api.is_service(member) {
                        // `game.Players`: services are children named after their class.
                        cur = ApiTy::Name(member.to_owned());
                    } else if let Some(ty) = api.prop(cls, member) {
                        cur = ApiTy::Name(ty.to_owned());
                    } else {
                        // Neither a property nor an event: a child looked up by name.
                        cur = ApiTy::Signal(api.event(cls, member)?.to_vec());
                    }
                    p += 2;
                }
                Some(":") if self.kind(p + 1) == Some(TokenKind::Ident) => {
                    let method = self.s(p + 1)?;
                    if self.s(p + 2) != Some("(") {
                        return None;
                    }
                    let after = self.close_paren(p + 2)?;
                    let arg = (after == p + 5).then(|| self.string_arg(p + 3)).flatten();
                    cur = match (&cur, method) {
                        (ApiTy::Signal(params), "Wait") => {
                            let first = params.first().filter(|t| **t != "?")?;
                            ApiTy::Name((*first).to_owned())
                        }
                        (ApiTy::Signal(_), "Connect" | "Once" | "ConnectParallel") => {
                            ApiTy::Name("RBXScriptConnection".to_owned())
                        }
                        (ApiTy::Signal(_), _) => return None,
                        (ApiTy::Name(cls), _) => {
                            let cls = base(cls);
                            match method {
                                "GetService" => {
                                    let svc = arg.filter(|a| api.is_service(a))?;
                                    ApiTy::Name(svc)
                                }
                                "FindFirstChild" | "FindFirstAncestor" => {
                                    ApiTy::Name("Instance?".to_owned())
                                }
                                "FindFirstChildOfClass"
                                | "FindFirstChildWhichIsA"
                                | "FindFirstAncestorOfClass"
                                | "FindFirstAncestorWhichIsA" => {
                                    let c = arg.filter(|a| api.is_class(a))?;
                                    ApiTy::Name(format!("{c}?"))
                                }
                                "Clone" if api.method(cls, "Clone").is_some() => {
                                    ApiTy::Name(cls.to_owned())
                                }
                                _ => ApiTy::Name(api.method(cls, method)?.to_owned()),
                            }
                        }
                    };
                    p = after;
                }
                _ => return Some((cur, p)),
            }
        }
    }

    /// Start of the `a.b:c(...).d` chain that ends just before `end`.
    fn chain_start(&self, end: usize) -> Option<usize> {
        let mut p = end.checked_sub(1)?;
        loop {
            if self.s(p) == Some(")") {
                let mut depth = 0i32;
                loop {
                    match self.s(p) {
                        Some(")") => depth += 1,
                        Some("(") => {
                            depth -= 1;
                            if depth == 0 {
                                break;
                            }
                        }
                        _ => {}
                    }
                    p = p.checked_sub(1)?;
                }
                p = p.checked_sub(1)?; // callee name or `new`
            }
            if self.kind(p) != Some(TokenKind::Ident) {
                return None;
            }
            match p.checked_sub(1).and_then(|q| self.s(q)) {
                Some("." | ":") => p -= 2,
                _ => return Some(p),
            }
        }
    }

    /// Parameter names of the function whose `function` keyword is at `pos`, and the
    /// position after the closing `)`.
    fn params(&self, pos: usize) -> Option<(Vec<String>, usize)> {
        if self.s(pos + 1) != Some("(") {
            return None;
        }
        let after = self.close_paren(pos + 1)?;
        let mut names = Vec::new();
        let mut p = pos + 2;
        while p + 1 < after {
            if self.kind(p) == Some(TokenKind::Ident) && matches!(self.s(p - 1), Some("(" | ",")) {
                names.push(self.s(p)?.to_owned());
            }
            p += 1;
        }
        Some((names, after))
    }
}

/// Matching `end`/`until` for every block opener, as sig positions.
fn block_ends(pass: &Pass<'_>) -> HashMap<usize, usize> {
    let mut ends = HashMap::new();
    // (opener position, waits for `do`)
    let mut stack: Vec<(usize, bool)> = Vec::new();
    for p in 0..pass.sig.len() {
        if pass.kind(p) != Some(TokenKind::Keyword) {
            continue;
        }
        match pass.s(p) {
            Some("function" | "repeat") => stack.push((p, false)),
            Some("if") => {
                let prev = p.checked_sub(1).and_then(|q| pass.s(q));
                let expression = matches!(
                    prev,
                    Some(
                        "=" | "("
                            | ","
                            | "["
                            | "{"
                            | "return"
                            | "and"
                            | "or"
                            | "not"
                            | "=="
                            | "~="
                            | "<"
                            | ">"
                            | "<="
                            | ">="
                            | ".."
                            | "+"
                            | "-"
                            | "*"
                            | "/"
                            | "%"
                            | "^"
                            | "#"
                            | "//"
                    )
                );
                if !expression {
                    stack.push((p, false));
                }
            }
            Some("for" | "while") => stack.push((p, true)),
            Some("do") => match stack.last_mut() {
                Some((_, waits)) if *waits => *waits = false,
                _ => stack.push((p, false)),
            },
            Some("end" | "until") => {
                if let Some((open, _)) = stack.pop() {
                    ends.insert(open, p);
                }
            }
            _ => {}
        }
    }
    ends
}

pub(crate) fn infer_api_types(src: &str, tokens: &[Token]) -> ApiTypes {
    let sig: Vec<usize> = tokens
        .iter()
        .enumerate()
        .filter(|(_, t)| !matches!(t.kind, TokenKind::Whitespace | TokenKind::Comment))
        .map(|(i, _)| i)
        .collect();
    let mut pass = Pass {
        src,
        tokens,
        sig,
        env: Vec::new(),
    };
    let ends = block_ends(&pass);
    let line_index = LineIndex::from_source(src);
    let mut out = ApiTypes::default();
    // Enclosing function bodies, innermost last: (function position, end position).
    let mut open_fns: Vec<(usize, usize)> = Vec::new();
    let n = pass.sig.len();
    for p in 0..n {
        while open_fns.last().is_some_and(|&(_, e)| e <= p) {
            open_fns.pop();
        }
        let scope_end = open_fns.last().map_or(n, |&(_, e)| e);
        let word = pass.s(p).unwrap_or("");
        if word == "function" && pass.kind(p) == Some(TokenKind::Keyword) {
            let Some(&end) = ends.get(&p) else { continue };
            open_fns.push((p, end));
            let Some((names, body)) = pass.params(p) else {
                continue;
            };
            // `<signal>:Connect(function(...)`
            if p >= 4
                && pass.s(p - 1) == Some("(")
                && matches!(pass.s(p - 2), Some("Connect" | "Once" | "ConnectParallel"))
                && pass.s(p - 3) == Some(":")
            {
                let colon = p - 3;
                let from_chain = pass
                    .chain_start(colon)
                    .and_then(|start| pass.expr(start, Some(colon)))
                    .and_then(|(ty, _)| match ty {
                        ApiTy::Signal(params) => Some(params),
                        ApiTy::Name(_) => None,
                    });
                let params = from_chain.or_else(|| {
                    // Receiver of unknown type: only an event name that every class
                    // declaring it types the same way.
                    let event = (pass.s(colon - 2) == Some("."))
                        .then(|| pass.s(colon - 1))
                        .flatten()?;
                    api().unique_event(event).map(<[_]>::to_vec)
                });
                if let Some(params) = params {
                    let mut typed = Vec::new();
                    for (name, ty) in names.iter().zip(params.iter()) {
                        if *ty == "?" {
                            continue;
                        }
                        typed.push((name.clone(), (*ty).to_owned()));
                        pass.env.push(Binding {
                            name: name.clone(),
                            ty: ApiTy::Name((*ty).to_owned()),
                            from: body,
                            to: end,
                        });
                    }
                    if !typed.is_empty() {
                        out.callback_params.insert(pass.sig[p], typed);
                    }
                }
            }
            continue;
        }
        if pass.kind(p) != Some(TokenKind::Ident) {
            continue;
        }
        let prev = p.checked_sub(1).and_then(|q| pass.s(q));
        // `name = ...` reassigns: the old binding stops here.
        if pass.s(p + 1) == Some("=") && !matches!(prev, Some("." | ":" | "local")) {
            for b in pass
                .env
                .iter_mut()
                .filter(|b| b.name == word && b.from <= p && p < b.to)
            {
                b.to = p;
            }
            continue;
        }
        // `local name = <typed chain>`
        if prev == Some("local") && pass.s(p + 1) == Some("=") {
            let Some((ty, after)) = pass.expr(p + 2, None) else {
                continue;
            };
            if pass.s(after).is_some_and(|t| BINARY_OPS.contains(&t))
                || matches!(pass.s(after), Some("." | ":"))
            {
                continue;
            }
            out.locals.push(InferredLocal {
                name: word.to_owned(),
                line: line_index.line_of(pass.tokens[pass.sig[p]].start),
                inferred_type: ty.display(),
            });
            pass.env.push(Binding {
                name: word.to_owned(),
                ty,
                from: after,
                to: scope_end,
            });
        }
    }
    out
}

/// Insert non-destructive `-- @inferred-params ...` comments above untyped functions
/// (strictly idempotent — skips functions that already have an `@inferred-params` line above them).
pub fn inject_inferred_param_comments(src: &str, sigs: &[InferredFunctionSig]) -> (String, usize) {
    inject_type_comments(src, sigs, &[])
}

/// Same as [`inject_inferred_param_comments`], plus one `-- @inferred-locals ...` line above
/// each line that declares API-typed locals. A local named like its type
/// (`local Players = game:GetService("Players")`) gets no comment.
pub fn inject_type_comments(
    src: &str,
    sigs: &[InferredFunctionSig],
    locals: &[InferredLocal],
) -> (String, usize) {
    let mut params_by_line: BTreeMap<usize, &InferredFunctionSig> = BTreeMap::new();
    for sig in sigs {
        // Anonymous functions are annotated only with API evidence (Connect callbacks).
        if !sig.name.starts_with("<anon@") || sig.from_api {
            params_by_line.entry(sig.line).or_insert(sig);
        }
    }
    let mut locals_by_line: BTreeMap<usize, Vec<&InferredLocal>> = BTreeMap::new();
    for local in locals {
        if local.name != base(&local.inferred_type) {
            locals_by_line.entry(local.line).or_default().push(local);
        }
    }
    if params_by_line.is_empty() && locals_by_line.is_empty() {
        return (src.to_owned(), 0);
    }
    // Lines that begin inside a multi-line string or block comment (`[[...]]`, `--[[...]]`):
    // a comment line inserted there would become part of the string or comment.
    let mut inside: Vec<(usize, usize)> = super::lexer::tokenize(src)
        .into_iter()
        .filter(|t| matches!(t.kind, TokenKind::String | TokenKind::Comment))
        .map(|t| (t.start, t.end))
        .collect();
    inside.retain(|&(start, end)| src[start..end].contains('\n'));
    let mut span = 0usize;
    // `split_inclusive` keeps each line's own ending, so CRLF files stay CRLF.
    let lines: Vec<&str> = src.split_inclusive('\n').collect();
    let mut out =
        String::with_capacity(src.len() + (params_by_line.len() + locals_by_line.len()) * 64);
    let mut inserted = 0usize;
    let mut offset = 0usize;
    for (idx, line) in lines.iter().enumerate() {
        let lineno = idx + 1;
        while span < inside.len() && inside[span].1 <= offset {
            span += 1;
        }
        let starts_inside = span < inside.len() && inside[span].0 < offset;
        if !starts_inside {
            let indent: String = line
                .chars()
                .take_while(|c| *c == ' ' || *c == '\t')
                .collect();
            let newline = if line.ends_with("\r\n") { "\r\n" } else { "\n" };
            let prev = |back: usize| idx.checked_sub(back).map(|i| lines[i]).unwrap_or("");
            let locals_tag_above = prev(1).contains("@inferred-locals");
            if let Some(sig) = params_by_line.get(&lineno) {
                let above = if locals_tag_above { prev(2) } else { prev(1) };
                if !above.contains("@inferred-params") {
                    let summary: Vec<String> = sig
                        .params
                        .iter()
                        .map(|p| format!("{}: {}", p.name, p.inferred_type))
                        .collect();
                    out.push_str(&indent);
                    out.push_str("-- @inferred-params ");
                    out.push_str(&summary.join(", "));
                    out.push_str(newline);
                    inserted += 1;
                }
            }
            if let Some(found) = locals_by_line.get(&lineno)
                && !locals_tag_above
            {
                let summary: Vec<String> = found
                    .iter()
                    .map(|l| format!("{}: {}", l.name, l.inferred_type))
                    .collect();
                out.push_str(&indent);
                out.push_str("-- @inferred-locals ");
                out.push_str(&summary.join(", "));
                out.push_str(newline);
                inserted += 1;
            }
        }
        out.push_str(line);
        offset += line.len();
    }
    (out, inserted)
}

#[cfg(test)]
mod lesson_tests {
    use crate::decompile_polish::polish_luau_source_with_options;

    fn local_types(src: &str) -> Vec<(String, String)> {
        polish_luau_source_with_options(src, false)
            .inferred_locals
            .into_iter()
            .map(|l| (l.name, l.inferred_type))
            .collect()
    }

    fn pairs(list: &[(&str, &str)]) -> Vec<(String, String)> {
        list.iter()
            .map(|(a, b)| ((*a).to_owned(), (*b).to_owned()))
            .collect()
    }

    #[test]
    fn api_types_follow_typed_chains_only() {
        let src = "local a1 = game:GetService(\"Players\")\n\
            local a2 = a1.LocalPlayer\n\
            local a3 = a2.CharacterAdded:Wait()\n\
            local a4 = a3:FindFirstChildOfClass(\"Humanoid\")\n\
            local a5 = Instance.new(\"Part\")\n\
            local a6 = a5.Position\n\
            local a7 = workspace.Map.Spawn\n\
            local a8 = a5.Position + Vector3.new(0, 1, 0)\n\
            local a9 = game.Lighting\n\
            local b1 = a2.Character or a3\n\
            local b2 = game:GetService(\"NotAService\")\n";
        assert_eq!(
            local_types(src),
            pairs(&[
                ("a1", "Players"),
                ("a2", "Player"),
                ("a3", "Model"),
                ("a4", "Humanoid?"),
                ("a5", "Part"),
                ("a6", "Vector3"),
                ("a9", "Lighting"),
            ])
        );
    }

    #[test]
    fn reassigned_local_stops_carrying_its_type() {
        let src = "local a1 = workspace.CurrentCamera\na1 = get()\nlocal a2 = a1.CFrame\n";
        assert_eq!(local_types(src), pairs(&[("a1", "Camera")]));
    }

    #[test]
    fn connect_callback_params_get_event_types() {
        let src = "local a1 = Instance.new(\"Part\")\n\
            a1.Touched:Connect(function(p1)\n\
            \tlocal a2 = p1.Position\n\
            end)\n\
            game:GetService(\"Players\").PlayerAdded:Connect(function(p2)\n\
            \tp2.CharacterAdded:Once(function(p3) end)\n\
            end)\n\
            unknown.PlayerAdded:Connect(function(p4) end)\n\
            unknown.Touched:Connect(function(p5) end)\n";
        let res = polish_luau_source_with_options(src, true);
        let cb: Vec<(String, String)> = res
            .inferred_signatures
            .iter()
            .filter(|s| s.from_api)
            .flat_map(|s| {
                s.params
                    .iter()
                    .map(|p| (p.name.clone(), p.inferred_type.clone()))
            })
            .collect();
        // `unknown.Touched` is not typed: Humanoid.Touched passes two parts, BasePart one.
        // The renamer runs first, so some parameters carry new names.
        assert_eq!(
            cb,
            pairs(&[
                ("hit", "BasePart"),
                ("player", "Player"),
                ("p3", "Model"),
                ("p4", "Player"),
            ])
        );
        assert!(res.source.contains("-- @inferred-locals"), "{}", res.source);
        let again = polish_luau_source_with_options(&res.source, true).source;
        assert_eq!(again, res.source);
    }

    #[test]
    fn type_tested_param_gets_no_single_type() {
        // conformance constructs.luau: `f` returns non-numbers early, then counts down numbers
        let src = "local function f(p1)\n\tif type(p1) ~= \"number\" then return p1 end\n\treturn p1 + 1\nend\n\
            local function g(p2) return p2 + 1 end\n";
        let out = polish_luau_source_with_options(src, true).source;
        assert_eq!(out.matches("@inferred-params").count(), 1, "{out}");
        assert!(out.contains("-- @inferred-params p2: number"), "{out}");
    }

    #[test]
    fn length_operator_does_not_force_table_type_over_strings() {
        let src = "local function isEmpty(p1)\n\treturn #p1 == 0\nend\n\
            local function trimHead(p2)\n\tif #p2 == 0 then return p2 end\n\treturn p2:sub(2, #p2)\nend\n\
            local function pushItem(p3, p4)\n\ttable.insert(p3, p4)\nend\n";
        let out = polish_luau_source_with_options(src, true).source;
        assert!(!out.contains("p1:"), "{out}");
        assert!(out.contains("-- @inferred-params p2: string"), "{out}");
        assert!(out.contains("-- @inferred-params p3: { any }"), "{out}");
    }

    #[test]
    fn annotation_never_lands_inside_a_long_string() {
        let src = "local s = [[\nabc]] local function f(p1) p1:FireServer(1) end\nlocal function g(p1) p1:FireServer(2) end\n";
        let out = polish_luau_source_with_options(src, true).source;
        assert!(
            out.starts_with("local s = [[\nabc]] local function f("),
            "{out}"
        );
        assert_eq!(out.matches("@inferred-params").count(), 1, "{out}");
        let again = polish_luau_source_with_options(&out, true).source;
        assert_eq!(again, out);
    }

    #[test]
    fn annotation_keeps_crlf_line_endings() {
        let src = "local x = 1\r\nlocal function g(p1) p1:FireServer(2) end\r\n";
        let out = polish_luau_source_with_options(src, true).source;
        assert!(out.contains("@inferred-params"), "{out}");
        assert!(!out.replace("\r\n", "").contains('\n'), "{out:?}");
    }
}
