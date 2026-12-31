<div align="center">

# Alternative Decompile

**Potassium Rojo TUI** · export, convert and map Roblox Luau projects offline

![version](https://img.shields.io/badge/version-0.5.0-blue)
![platform](https://img.shields.io/badge/platform-Windows-0078D6)
![rust](https://img.shields.io/badge/Rust-edition%202024-orange)
![python](https://img.shields.io/badge/Python-3.x-3776AB)

</div>

Alternative Decompile turns a Roblox game exported from the **Potassium** executor into an
editable [Rojo](https://rojo.space)-style workspace, fills gaps with offline bytecode
decompilers, and writes a cross-linked reference (`_ref/`) of scripts, `require()` graphs,
remotes and game mechanics that both people and AI coding agents can query.

> [!NOTE]
> This project is an **exporter and analysis layer**, not a Luau decompiler of its own.
> In-game decompilation uses Potassium's native `decompile()`. Scripts that fail there can be
> decompiled offline by the external Tovek `luau-lifter` and other decompilers you configure.

---

## Contents

- [Highlights](#highlights)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Build](#build)
- [Quick start](#quick-start)
- [Command line](#command-line)
- [Configuration](#configuration)
- [The `_ref/` reference](#the-_ref-reference)
- [Project layout](#project-layout)
- [Development](#development)
- [Documentation](#documentation)
- [Third-party notices](#third-party-notices)

## Highlights

| | |
|---|---|
| **Unified in-game exporter** | One Luau script exports scripts, remotes and their hierarchy to a single `.ahl` file (or a native `.rbxl`/`.rbxlx` place), with three modes: `Auto`, `Bytecode-Only` and `Native`. |
| **Terminal UI and CLI** | `potassium-rojo-tui.exe` browses inputs, converts them, and never modifies the original input. Output is staged and published only on success. |
| **Offline decompile chain** | Unpacks `RSB1` and `Zstd` bytecode containers, runs Tovek with retries, optional fallback decompilers, and a built-in Rust disassembler as the last pass. Results are cached outside the input folder. |
| **Post-processing** | `--polish` renames anonymous locals safely, annotates `string.char(...)` literals and can add inferred parameter hints (`--annotate-types`). |
| **Static analysis (`_ref/`)** | Maps `require()` graphs, remote senders and listeners, payload shapes, execution flows, state-bus attributes and tags, OOP classes and UI handlers. |
| **AI agent ready** | A built-in stdio MCP server (`--mcp`) and auto-written MCP configs for common coding agents. |
| **Live Mode** | Decompiles while the game runs and rebuilds the workspace in generations, with a diff between them. See [LIVE-MODE.md](dev/LIVE-MODE.md). |

## How it works

```text
 Roblox (Potassium executor)              Your PC (offline)
 ─────────────────────────────            ──────────────────────────────────────────────
 Potassium Decompiler.luau                potassium-rojo-tui.exe
   native decompile()          ──.ahl──▶    convert ─▶ Rojo workspace (editable Luau)
   bytecode/<hash>.bin dumps   ─────────▶   Tovek / fallback / disassembler for failures
                                             analyzer ─▶ _ref/  (Markdown, graph.json, SQLite)
                                             --mcp    ─▶ AI agents query the workspace
```

1. **Export** inside the game with `Roblox scripts/Potassium Decompiler.luau`.
2. **Convert** the export with the TUI or `--convert`. Rojo itself is not needed for conversion.
3. **Explore** the generated `_ref/` pages, or let an AI agent query them through MCP.

## Requirements

| Component | Needed for |
|---|---|
| **Windows** | The TUI, launchers and release scripts are Windows-only. |
| **Potassium executor** with `writefile` | Running the in-game exporter. Other executor APIs (`getscripts`, `getscriptbytecode`, `getscripthash`, `saveinstance`, ...) are optional and used when present. |
| **Rust toolchain** (edition 2024) | Building `potassium-rojo-tui.exe` from `dev/`. |
| **Python 3.11+** (standard library only) | The background analyzer that writes `_ref/`. The TUI finds Python automatically. |
| **Tovek `luau-lifter`** (optional) | Offline decompilation of scripts that failed in-game. It can be downloaded and verified by the app. |
| **Rojo** (optional) | Only if you want Rojo's own sync or build features afterwards. |

## Build

The executable is not committed to Git. Build it from the `dev/` tree:

```powershell
cd dev
cargo build --release --bins --locked
```

Copy `dev\target\release\potassium-rojo-tui.exe` to the repository root, next to
`Start Potassium Rojo TUI.cmd`. Full release packages with checksums are produced by
`dev\scripts\Release.ps1` (see [RELEASE.md](dev/scripts/RELEASE.md)).

## Quick start

**1. Export in game.** Run `Roblox scripts/Potassium Decompiler.luau` in Potassium and pick a
format and mode:

| Mode | Behaviour |
|---|---|
| `Auto` *(default)* | Tries native `decompile()`, dumps bytecode on failure, and switches to bytecode-only dumping after 12 consecutive native failures. |
| `Bytecode-Only` | Skips in-game decompile and dumps hierarchy, remotes and bytecode for offline decompilation. |
| `Native` | Runs native `decompile()` on every script and still dumps bytecode on failure. |

The export folder contains `export.ahl`, `bytecode/` when needed, `missing-source/`
diagnostics and a `HOW-TO-CONVERT.md`.

For headless runs, set options before running the script:

```lua
getgenv().__AHL_EXPORT_OPTIONS = {
    OutputFormat = "ahl", -- omit to show the picker; "roblox", "rbxlx" or "legacy" also exist
    Headless = true,
    -- Root = game:GetService("ReplicatedStorage"), -- optional subtree, default is game
}
```

**2. Convert.** Start `Start Potassium Rojo TUI.cmd`, select the `.ahl`, `.rbxl`, `.rbxlx`,
`manifest.json` or export folder, press `C` and confirm. Without a saved destination, the TUI
creates `<input>-rojo` next to the input and never overwrites existing files.

Optionally run `Enable AHL files.cmd` once to open `.ahl` files with the TUI by double-click.
It only changes current-user file associations and needs no admin rights.

**Useful keys**

| Key | Action |
|---|---|
| `C` | Convert the selected input |
| `S` | Save a destination folder |
| `T` | Toggle Tovek |
| `U` | Update Tovek |
| `V` | Start or stop the Live Mode receiver |
| `I` / `L` | Details / full log |
| `1` `2` `D` | Switch drives |
| `Esc` | Cancel safely |

## Command line

```text
potassium-rojo-tui [--no-tovek] [--no-tovek-update] [--workspace <folder> | --input <file> | <file>]
potassium-rojo-tui --inspect <file-or-export-folder>
potassium-rojo-tui --inspect-bytecode <file.bin|file.luac> [--cfg] [--json]
potassium-rojo-tui --polish <file-or-workspace> [--in-place | --out <dir>] [--annotate-types] [--json]
potassium-rojo-tui --diff <old-workspace> <new-workspace> [--compact | --md]
potassium-rojo-tui --convert [--no-tovek] [--no-tovek-update] [--polish|--no-polish] [--annotate-types] <input> <empty-output-folder> [project-name]
potassium-rojo-tui --convert-native [--no-tovek] [--no-tovek-update] [--polish|--no-polish] [--annotate-types] <native-export-dir> <empty-output-folder> [project-name]
potassium-rojo-tui --reindex <converted-workspace> [--spy-log <log.jsonl>] [--previous <old-ws>] [--watch <file>]
potassium-rojo-tui --query <converted-workspace> <subcommand> [args...] [--compact]
potassium-rojo-tui --mcp <converted-workspace>
potassium-rojo-tui --setup-mcp <converted-workspace>
potassium-rojo-tui --update-tovek [--check]
```

`--query` subcommands: `overview`, `surface`, `clusters`, `graph`, `path`, `impact`, `uimap`,
`diff`, `remote`, `callers`, `trace`, `symbol`, `table`, `mechanic`, `flows`, `statebus`,
`classes`, `dossier`, `health`, `search`, `slice`.

`--convert` takes positional arguments. Do not pass `--output`.

## Configuration

Copy `potassium-rojo-tui.example.json` to `potassium-rojo-tui.json` next to the app or the
workspace. Keep machine-specific paths out of Git (the file is already in `.gitignore`).

| Key | Default | Purpose |
|---|---|---|
| `tovekPath` | `""` | Path to `luau-lifter.exe`. Empty uses discovery. |
| `tovekArgs` | `["-e"]` | Extra arguments for Tovek. |
| `tovekAutoUpdate` | `false` | Opt-in: check for new Tovek releases every 24 hours. Also `POTASSIUM_TOVEK_AUTO_UPDATE=1`; `--no-tovek-update` turns it off. `U` / `--update-tovek` update on demand. |
| `tovekStyle` | `"default"` | Tovek output style: `"default"` or `"compact"`. |
| `tovekAssumeStandardLibraries`, `tovekAssumeNoNan`, `tovekSynthesizeArithmeticLoops`, `tovekDontReuseVar`, `tovekEmitUpvalueAnalysis` | `false` | Tovek decompile flags. |
| `tovekDisasmFallback` | `true` | Use the built-in disassembler when every decompiler refuses a script. |
| `tovekCacheDir` | `""` | Cache location. Empty uses the app cache under `%LOCALAPPDATA%`. |
| `fallbackDecompilers` | `[]` | Extra command-line decompilers tried after Tovek. |
| `fissionPath` | found | `Fission.Batch.exe` ([SecondNewtonLaw/Fission](https://github.com/SecondNewtonLaw/Fission), MIT). When present it runs before Tovek; on Roblox scripts it gets far more functions right. |
| `fissionEnabled` | `true` | `false` skips Fission even when it is found. |
| `fissionBudgetMs` | `60000` | Per-script time limit passed to Fission. |

Tovek is found in this order: `POTASSIUM_TOVEK` environment variable, `potassium-rojo-tui.json`,
the managed auto-updated copy, then `PATH`. Details: [NATIVE-EXPORTER.md](NATIVE-EXPORTER.md).

Fission is found in this order: `POTASSIUM_FISSION` (a path, or `off`), `fissionPath`,
`tools\fission\Fission.Batch.exe` next to the app or under `%LOCALAPPDATA%\PotassiumRojoTUI\tools\fission`,
then `PATH`. Keep `Fission.Batch.Worker.exe` in the same folder. The app does not download Fission.

## The `_ref/` reference

After conversion the analyzer writes these pages into the workspace:

| Page | Contents |
|---|---|
| `GAME-BRAIN.md` | Overview: game systems, core hub modules, subsystem map, top remotes, config tables |
| `FEATURES.md` | Named game systems (Shop, Combat ...): client and server scripts, buttons and keys, button to remote to server handler chains, systems map |
| `FLOWS.md` | Input, UI and loop to remote chains, call-graph hotspots |
| `PROTOCOL.md` | Static remote protocol: argument shapes, handler parameters |
| `GRAPHS.md` | Mermaid architecture graphs with integrity checks |
| `STATE-BUS.md`, `CLASSES.md` | Attribute and tag writers/readers, OOP class catalog |
| `MECHANICS.md`, `UI-MAP.md` | Mechanics index, ScreenGui to handler to remote map |
| `INDEX.md`, `REMOTES.md`, `CHANGES.md`, `UNRESOLVED.md` | Links, remotes, diff against a previous export, unresolved items |
| `AGENT-QUICKSTART.md`, `graph.json`, `query.sqlite` | Entry point for agents and machine-readable data |

Each conversion or `--reindex` also writes MCP configs for common agents (`.mcp.json`,
`.cursor/mcp.json`, `.vscode/mcp.json`, `.roo/mcp.json`) without removing servers you already
have. Run `--setup-mcp` after moving a workspace.

## Project layout

```text
.
├── Roblox scripts/            # In-game Luau scripts (exporter, live agent, identify, remote logger)
├── dev/                       # Source of truth
│   ├── src/
│   │   ├── bytecode/          # Container unpacking, bytecode parser, CFG and structured output
│   │   ├── decompile_polish/  # --polish post-processor
│   │   ├── tovek/             # Offline decompiler orchestration and verified updater
│   │   ├── import/            # AHL, Roblox XML and binary readers
│   │   └── bin/               # CLI entry point and the modular TUI (bin/tui/)
│   ├── scripts/               # Python analyzer, query engine and MCP server, release scripts
│   ├── tests/                 # Rust, Python and Luau tests with fixtures
│   └── vendor/rbx_binary/     # Patched vendored dependency with provenance
├── licenses/                  # Third-party license texts
├── START-HERE.txt             # Short user guide
└── potassium-rojo-tui.example.json
```

## Development

From `dev/`:

```powershell
cargo fmt --package rbxl-script-extractor --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --all-targets --locked
python -I tests\reference_analysis.py
python -I tests\live_receiver.py
python tests\exporter_instrumentation.py --luau luau   # needs luau
```

The full release gate (Rust, Luau, Python, Windows Terminal and Studio checks) runs through
`dev\scripts\Release.ps1`. Contributor guardrails live in [AGENTS.md](AGENTS.md).

## Documentation

| Document | Topic |
|---|---|
| [START-HERE.txt](START-HERE.txt) | Short user guide |
| [NATIVE-EXPORTER.md](NATIVE-EXPORTER.md) | Export modes, offline decompile chain, configuration |
| [REFERENCE-TOOL.md](REFERENCE-TOOL.md) | The `_ref/` analyzer (in Vietnamese) |
| [dev/DEV.md](dev/DEV.md) | Architecture and build |
| [dev/LIVE-MODE.md](dev/LIVE-MODE.md) | Live Mode and live probes |
| [dev/SCHEMA.md](dev/SCHEMA.md) | AHL format and hierarchy schema |
| [dev/README.md](dev/README.md) | Detailed exporter behaviour and safeguards |
| [dev/BACKLOG-v3.md](dev/BACKLOG-v3.md) | Roadmap and backlog |
| [dev/scripts/RELEASE.md](dev/scripts/RELEASE.md) | Release process |

## Third-party notices

Dependency attributions are in [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt) and the
license texts in [`licenses/`](licenses/). The vendored `rbx_binary` patch and its provenance
are documented in [`dev/vendor/rbx_binary/`](dev/vendor/rbx_binary/).

This repository does not include a license for the project itself.
