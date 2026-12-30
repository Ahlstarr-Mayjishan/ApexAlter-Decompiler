# Potassium Rojo TUI — Engineering Guardrails

## How agents work here (Codex, Gemini, Claude)

- **Branches**: work in your own worktree and branch. Open draft PRs only. Never merge, never push to `master`, never `git push --force`; merging is the owner's.
- **Scope**: change only the files the task names and stop when the task's done-condition is met. Anything outside scope goes in the report, not in the diff.
- **Never build**: anti-cheat or kick evasion, reading the live client outside Potassium, or tools that send or replay remotes. Never put keys, passwords, tokens or IPs in code, logs or reports.
- **Licenses**: no Astra decompiler code (no license) and no AGPL code. Tovek is MIT: keep its notice.
- **Lean**: one short pipeline beats many modules; no over-engineering. Name a variable only with evidence, otherwise keep `v1`/`u1`.
- **Cheapest worker first**: mechanical work (build, test, count, grep) runs as a script, not a model. Pick effort by difficulty: low for easy, medium for one function or a small test, high for multi-file or unexplained failures; xhigh/ultra only after high failed or when asked. Say the chosen effort in the report.
- **Quota**: no Persistent or Fast mode unless the owner turns it on for that task; never buy credits. Two tries per task, then stop and report. When a plan limit is reached, stop and wait for the reset; do not hand unfinished work to another tool or session.
- **Report** in Vietnamese, two parts only: `Cần merge` (each PR: merge now, or what to run on the PC first) and `Đã xong` (only work actually finished).

## Repository & Workspace Hygiene

- Keep all user-facing `.luau` scripts inside `Roblox scripts/` (never leave loose `.luau` files at repository root).
- Keep `dev/Potassium Decompiler.luau`, `Roblox scripts/Potassium Decompiler.luau`, and `C:\Users\Zlota\AppData\Local\Potassium\workspace\Potassium Decompiler.luau` in sync after Luau changes.
- Never modify read-only external benchmark datasets (such as `blackout revival/RobloxStudio_REF/...`).
- Before finishing any task or commit, clean temporary exports (`__live_*` in Potassium workspace), `%TEMP%` test outputs, `dev/.build/`, `dev/target/`, and `__pycache__/`.

## Live Potassium Exporter (`dev/Potassium Decompiler.luau`)

- Headless dispatch uses `getgenv().__AHL_EXPORT_OPTIONS` (never `POTASSIUM_EXPORTER_OPTIONS`).
- **Heartbeat safety (prevent Error 267 kicks)**: Yield (`task.wait()`) periodically inside `getgc()`, `GetDescendants()`, `getconnections()`, and after large scripts (>32 KB), with hard `os.clock()` time budgets (1.5s–2.0s). Never block the main export dispatch with synchronous network calls such as `MarketplaceService:GetProductInfo` (run inside `task.spawn`).
- **JSON & UTF-8 hardening**: Sanitize all dynamic strings and numbers (`safeJsonString`, `safeJsonNumber`, `validUtf8`) before `HttpService:JSONEncode` to prevent `Can't convert to JSON` on invalid UTF-8 or `NaN`/`±inf`.
- **Luau scoping & formatting**: Forward-declare mutually recursive local functions (e.g., `local walkFn` before `local function walkTable`) and pass `stylua --check` before syncing or releasing.

## Analyzer, Polisher & Query Engine (`dev/`)

- **Multi-MB script scaling**: Real games (e.g. TSB) contain 9+ MB Luau scripts. Keep Rust `decompile_polish` and Python `resolver.py` passes `O(N)` or `O(N log N)` (use `LineIndex`, pre-indexed call maps, `bisect_right`), and always guard Rust UTF-8 string slicing with `floor_char_boundary`.
- **Summary budgets & determinism**: Every `_ref/*.md` summary page must remain strictly `<= PAGE_BYTES` (10,000 UTF-8 bytes) via `bounded_preview`. Sort all emitted sets/lists deterministically and never embed timestamps in `graph.json` or `_ref/query.sqlite`.
- **Network architecture heuristics**: In `arch_detect.py`, never match framework names (`Blink`, `Zap`, `ByteNet`, `Red`, `Comm`, `Knit`, `BridgeNet`) by filename/path alone — always require corroborating buffer/networking code evidence and maintain negative tests against gameplay name collisions.
- **Live-flow & upvalue fusion**: Always accept both string paths and dict records when fusing runtime `verifiedLiveFlows`, exclude `observed-upvalue` and `observed-live-flow` from static bindable counts, and normalize `Players/<Account>/...` clones back to canonical `Starter*` scripts.

## Build, CLI & Release Pipeline

- Run `Release.ps1` with `-SourceRoot "D:\Roblox Site\Scripting\ApexAlter Decompile\dev"` (run from the main checkout on master, not from a worktree) and **never edit source or test files while `Release.ps1` is running** (it verifies input hash stability).
- CLI `--convert` takes **positional** arguments: `potassium-rojo-tui.exe --convert <input> <empty-output-dir> [--polish] [--annotate-types]` (do not pass `--output`).
- After a passing `Release.ps1`, sync `potassium-rojo-tui.exe`, `SHA256SUMS.txt`, and `current-release.json` to the repo root and delete `dev/.build/` and `dev/target/`.

## Lessons Learned (read before touching these areas; append new ones)

- **Line endings**: the machine has `core.autocrlf=true`, so checkouts are CRLF and `stylua --check` (Release `format-luau`) fails on every `.luau`. `.gitattributes` pins `*.luau text eol=lf`; keep it. To rewrite working files after changing attributes, `git checkout-index -f` does NOT convert them: delete the single file, then `git checkout-index -- <file>`. Edit new Luau files with LF and run `stylua` twice (its output can differ on the first pass).
- **Release.ps1 and other threads**: run it only on a clean master with no other `Release.ps1`/`cargo` running, after rebasing onto master; merge fast-forward first. Release does not write `current-release.json`; build `binarySha256`/`archiveSha256` from `dev/.build/release-*/bin/potassium-rojo-tui.exe` and the `.zip.sha256.txt`, copy the exe and package `SHA256SUMS.txt` to the root, commit as `release: refresh checksums`.
- **Safety hooks**: recursive deletes (`rm -rf`, `Remove-Item -Recurse -Force`) and shell redirects to variable paths are blocked or need explicit user permission. Ask once with the exact paths; do not work around a denial. Test artifacts use a `__live_*` / scratch name so they can be cleaned later.
- **Live mode** (`dev/scripts/Potassium Live.luau` in-game, `dev/scripts/potassium_live.py` receiver, TUI key `V`, doc `dev/LIVE-MODE.md`): keep the two Luau copies identical. The agent skips `CorePackages`/`CoreGui` (about 40k engine scripts) unless `IncludeCore=true`; never decompile inside a signal handler. The receiver builds immutable `gen-N` folders with `--convert-native` (which already runs the analyzer; do not add `--reindex` after it, that doubled build time) and writes `live-diff.md` with `--diff`.
- **Incremental `build_graph` was evaluated and not done**: on a 1650-script game the analyzer takes 40 s (lex+parse about 17 s); whole-game passes depend on every script, and a pickled parse cache loads in about 60% of parse time. Real incrementality needs a dependency-graph rewrite of the resolve passes. TODO if it becomes a priority.
- **Native export format** (`manifest.partial.jsonl`, `sources/<hash>.luau`) ignores unknown JSON fields, which is how live records carry `liveId`/`rev`; the receiver compacts to the latest `rev` per `liveId`.
- **MCP is the agent brain**: point `--mcp` at the Live Mode output folder (the one holding `live-status.json`) and it follows new `gen-N` generations without restart; static workspaces reload when `graph.json`/`query.sqlite` change. Any new analyzer data must get an MCP path (tool, `get_feature_brief` section, or resource) in the same change. The quickstart tool list is `render.MCP_VISIBLE_TOOLS` and a test pins it to `mcp.MCP_TOOLS`.
- **Budget trimmers drop by value, not position**: `get_feature_brief` shrinks long lists and long strings before it drops source slices; on real games a list-order trimmer removed all code first. Benchmark new MCP tools on a real converted game, not only the tiny fixture.
- **Trim and limit by the query first**: `fit_to_budget(..., query)` drops the items least related to the call's query first and never one the query names; a trimmed reply lists `omittedNames` that the agent refetches with `query=<name>`. A tool's own `limit` must rank the same way (named items before path- or command-only matches), or the limit drops the named item before the budget runs. Measure with `tests/mcp_reply_sizes.py --report <file>`.
- **Lazy resolver caches must publish a sentinel before building** (`_field_bindable_kinds = {}`): building them calls `resolve()`, which can re-enter the same cache and recurse forever on inputs like `obj.Ev = Instance.new(cfg.Kind)`.
- **Table-field/module wrapper arg typing was evaluated and not done (Wave 14)**: typing `function M.f(p) ... FireServer(p)` from `M.f(x)` call sites, same-script and across `require`, typed 0 extra slots on the live game, BSS and King Legacy. Module tables escape or are reached through dynamic `require`s (9-59 per game), and only about 2 unknown slots per game had this shape. The code is on branch `claude/wave14-rejected`. Before an arg-typing wave, classify the unknown slots on 2+ real games; do not estimate from one audit.
- **Readability**: `averageReadability` counts missing-source scripts (FE server Scripts) as 0; quality targets use `decompiledReadability`, with `sourceCoverage` reported beside it. Do not raise metrics by changing denominators without reporting both numbers.
- **Privacy (Wave 20)**: never write real account names, DisplayNames or UserIds into any output, brief or report. Exporter and analyzer both scrub; keep the two DisplayName stoplists equal (a test pins them). Scrub typed objects before JSON serialization and text-scrub only `.md/.txt/.tsv/.csv` (text-scrubbing JSON rewrote journal keys when a username was `New`). In source, change only strings and comments: rewriting identifiers broke code when a DisplayName was a common word like `Health`. Accepted residuals are listed in `dev/BACKLOG-v3.md`. Privacy changes need a cross-family review; Gemini Neon and GPT Astra each found leaks the Claude verifier missed.
