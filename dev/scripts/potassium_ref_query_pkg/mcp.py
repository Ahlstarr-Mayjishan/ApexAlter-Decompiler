"""Zero-dependency Stdio MCP Server (JSON-RPC 2.0, newline & Content-Length framing)."""
from __future__ import annotations
import heapq
import json
import os
from pathlib import Path
import re
import sys
import threading
from . import live_probe
from .index import MCP_PROTOCOL_VERSION, VERSION, BUDGET_DEFAULT_BYTES, GameRefIndex, QueryError, clamp_budget_bytes, fit_to_budget  # noqa: F401  (MCP_PROTOCOL_VERSION kept for compat)

SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INSTRUCTIONS = (
    "Potassium game-reference brain for an exported Roblox game. Start with prompt `onboard-game` or tool `get_game_brain` "
    "(its `features` list names the game's systems; `lookup` section=features query=<name> opens one with its action chains). "
    "For any 'how does feature/action X work' question call `get_feature_brief` first (remotes, packets, flows, anti-cheat, "
    "runtime values and source slices in one call), then drill down with get_protocol / trace / get_script. "
    "In Live Mode call `get_live_status` for the current generation; `live_*` tools probe the running game. All tools are read-only."
)

_ALL_TOOLS = [
    {
        "name": "get_game_brain",
        "description": "Get an executive architectural overview of the exported Roblox game: stats, PageRank core hub modules, top active remotes, execution flows, most-called symbols, `features` (named game systems across client and server: triggers, remote count, which systems each uses), top folder `featureClusters` (subsystem, script/remote counts, entry script, top module), `decompileHealth` summary, `changesSinceLastExport` (scripts/remotes added, removed or changed since the previous export of the same place in this folder, or the --previous snapshot), mechanics counts, live gameContext, `argTypeGaps` (one line: unknown argument slots by reason plus runtime listener states), and `clientPacing` (one line: remotes the game's own client code paces; a known-safe pace, NOT the server limit).",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "get_remote_protocol",
        "description": "Inspect two-way RemoteEvent/RemoteFunction/Bindable protocols: senders, static argument shapes, literal action/command strings, handler parameter names, observed spy samples, and source lines. Network remotes carry `listener` {static, runtime: present|none|released|unknown, at?} (S->C) and, for slots still unknown, `unknownReason` per direction: no-runtime-listener | listened-not-fired | no-static-listener | c2s-not-captured | no-live-session | unresolved. `absent` lists slots the sender never passes (live evidence of >= 20 events). `payloadKeys` {c2s|s2c: {slot: {keys: {name: type|?}, via}}} / `payloadSignature` give table payload key names (handler field reads, sender table literals). `clientPacing` {command|\"*\": {minInterval (s), via: time-guard|debounce-wait|loop-wait|config-cooldown, pacedSites, totalSites, example}} (plus `pacing` one-liner and per-send `pacing`) is how fast the GAME'S OWN client sends that remote: a known-safe pace, NOT the server's limit; going faster is unverified and server limits are invisible from client code. With opt-in outgoing capture `liveTiming` {sends, minGapMs, p50GapMs, maxPerSecond, invokeRtt {p50Ms, p95Ms, incomplete}} and `observedVsClient` show the measured pace.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional remote path, name, or command substring filter."},
                "limit": {"type": "integer", "description": "Max remotes to return (default 10).", "default": 10},
                "untyped": {"type": "boolean", "description": "Only network remotes with unresolved argument slots (typedSlots + absentSlots < totalSlots), busiest first: the ones worth a live watch. Adds `unknownReasons` {reason: slots} over all untyped remotes and why each remote is unknown.", "default": False},
            },
        },
    },
    {
        "name": "trace_dependencies",
        "description": "Trace N-hop upstream (requiredBy) and downstream (requires) dependencies, cross-module function calls, remotes, exports, and execution flow for a script or ModuleScript.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Script name, logicalPath substring, or node ID."},
                "depth": {"type": "integer", "description": "BFS hop depth 1..4 (default 2).", "default": 2},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_mechanics",
        "description": "Query indexed game mechanics surfaces: CollectionService tags, runtime attributes, controls/keybinds, RunService loops, Marketplace IDs, gameplay/combat signals, core services, data tables, and live gameContext.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "all | tags | attributes | keybinds | loops | signals | marketplace | services | tables | context",
                    "default": "all",
                },
                "query": {"type": "string", "description": "Optional substring filter."},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "get_execution_flows",
        "description": "Query end-to-end execution flows linking Input/UI/Loop triggers to scripts, outbound Remotes, cross-module function calls, attributes, and gameplay signals.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional filter by script, trigger, remote, symbol, or signal."},
                "limit": {"type": "integer", "default": 25},
            },
        },
    },
    {
        "name": "find_symbol",
        "description": "Find ModuleScripts exporting a function/symbol and every static cross-module call site invoking it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Symbol name substring (case-insensitive)."},
                "limit": {"type": "integer", "default": 30},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_scripts",
        "description": "Regex search across all readable exported Luau scripts, returning original source line numbers and script paths.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regular expression pattern."},
                "limit": {"type": "integer", "default": 25},
                "ignore_case": {"type": "boolean", "default": True},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "read_script_lines",
        "description": "Read a specific range of original source lines (up to 250 lines) from an exported script by logical path or name.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "Script name or logicalPath substring."},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 80},
            },
            "required": ["script"],
        },
    },
    {
        "name": "get_feature_clusters",
        "description": "Group non-library, non-clone game scripts into functional feature/subsystem clusters (Combat, Inventory, Shop, UI, Boss, etc.) with entry scripts, core modules, and active remotes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "Max clusters to return (default 16).", "default": 16},
            },
        },
    },
    {
        "name": "find_remote_callers_deep",
        "description": "Trace multi-hop transitive callers backwards (up to 4 hops) from a Remote/Bindable through intermediate modules all the way to UI/Input/Loop entry scripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Remote/Bindable path, name, or command substring."},
                "depth": {"type": "integer", "description": "Max upstream hop depth 1..4 (default 3).", "default": 3},
            },
            "required": ["query"],
        },
    },
    {
        "name": "inspect_data_table",
        "description": "Extract structured top-level key/value entries and scalar fields directly from a pure-data/config ModuleScript (e.g. ItemDatabase, StatusEffectDatabase, Skins) without reading thousands of raw lines.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "ModuleScript name or logicalPath substring."},
                "key_filter": {"type": "string", "description": "Optional case-insensitive substring filter on keys or scalar fields.", "default": ""},
                "limit": {"type": "integer", "description": "Max entries to return (default 30, max 80).", "default": 30},
            },
            "required": ["script"],
        },
    },
    {
        "name": "get_state_bus",
        "description": "Query the reactive State Bus XREF matrix linking Writers (SetAttribute/AddTag) -> Readers (GetAttribute/HasTag) and Listeners (GetAttributeChangedSignal/GetInstanceAddedSignal) across scripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional attribute/tag key or script path substring filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max entries per category (default 30, max 80).", "default": 30},
            },
        },
    },
    {
        "name": "get_classes",
        "description": "Query the OOP Metatable Class Catalog (constructors, methods, fields, inheritance, and instantiating scripts) recovered from .__index / setmetatable patterns.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional class name, __type, method, field, or script substring filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max classes to return (default 30, max 80).", "default": 30},
            },
        },
    },
    {
        "name": "get_script_dossier",
        "description": "Return a one-shot complete dossier for any script: context (client/server/shared), decompiler provenance & readability score, dependencies, remotes sent/listened, attributes/tags touched, OOP classes, and function outline.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "Script name or logicalPath substring."},
            },
            "required": ["script"],
        },
    },
    {
        "name": "get_decompile_health",
        "description": "Audit decompilation coverage, provenance breakdown (native/Tovek/Pass-4/missing), anonymous variable density, and critical high-centrality scripts with low readability or fallback disassembly.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional path or provenance filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max items per list (default 30, max 80).", "default": 30},
            },
        },
    },
    {
        "name": "render_subgraph",
        "description": "Draw a verified, token-minimal N-hop subgraph (compact 1-line arrows and syntax-safe Mermaid flowchart) around ANY Script, Remote/Bindable, Attribute, or Tag across require, remote, and state-bus edges.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Script, Remote, Attribute, or Tag name/path substring."},
                "depth": {"type": "integer", "description": "Neighborhood hop depth 1..4 (default 2).", "default": 2},
                "format": {"type": "string", "enum": ["compact", "mermaid", "json"], "description": "Output format (default 'compact' for lowest token usage).", "default": "compact"},
                "max_nodes": {"type": "integer", "description": "Max nodes to include (4..60, default 24).", "default": 24},
                "include_libraries": {"type": "boolean", "description": "Include Packages/React library nodes (default false).", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "find_shortest_path",
        "description": "Find the exact shortest causal/dependency path between ANY two entities (Script, Remote, Attribute, or Tag) across require, remote, and state-bus edges, with compact steps and syntax-safe Mermaid diagram.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Starting entity name or path substring."},
                "target": {"type": "string", "description": "Destination entity name or path substring."},
                "max_hops": {"type": "integer", "description": "Maximum hop budget 1..10 (default 6).", "default": 6},
                "undirected": {"type": "boolean", "description": "Allow traversing edges in either direction immediately (default false; auto-falls back if directed path missing).", "default": False},
            },
            "required": ["source", "target"],
        },
    },
    {
        "name": "analyze_impact",
        "description": "Compute exact upstream callers and downstream dependencies/remotes/state-bus blast radius for any Script, Remote, Attribute, or Tag, layered by hop distance with a compact Mermaid diagram.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Target Script, Remote, Attribute, or Tag substring."},
                "depth": {"type": "integer", "description": "Max hop depth 1..5 (default 3).", "default": 3},
                "direction": {"type": "string", "enum": ["both", "upstream", "downstream"], "description": "Impact direction (default 'both').", "default": "both"},
                "include_libraries": {"type": "boolean", "description": "Include Packages/ library nodes (default false).", "default": False},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_ui_map",
        "description": "Query the ScreenGui -> Button -> Handler Script -> Outbound Remote map (fusing static StarterGui/PlayerGui scripts with live captured uiButtons).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional ScreenGui, button label, script, or remote substring filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max ScreenGuis to return (default 30, max 80).", "default": 30},
            },
        },
    },
    {
        "name": "get_update_diff",
        "description": "Compute a semantic game update diff against an older converted workspace: added/removed Remotes & commands, State Bus Attributes/Tags, OOP Class method changes, and Data/Balance Table field diffs (e.g. Damage 55 -> 62).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "old_workspace": {"type": "string", "description": "Path to older converted workspace (leave empty to read embedded CHANGES snapshot).", "default": ""},
                "as_markdown": {"type": "boolean", "description": "Include formatted Markdown report string (default false).", "default": False},
            },
        },
    },
    {
        "name": "get_packet_protocol",
        "description": "Binary packet protocol (Family #6: Blink/ByteNet/Zap/custom buffer codecs): PacketID -> event name -> direction C->S / S->C -> typed field schema, with the scripts that read or write it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional packet name, namespace or numeric id.", "default": ""},
                "direction": {"type": "string", "description": "Optional: C->S, S->C, both.", "default": ""},
                "limit": {"type": "integer", "description": "Max packets (default 30, max 80).", "default": 30},
            },
        },
    },
    {
        "name": "get_anti_cheat_map",
        "description": "Client/server integrity checks with script:line evidence: Kick, WalkSpeed/CFrame watchers, Heartbeat/dt watchdogs, debug.info/getfenv hook traps, cooldowns and nonces, plus server scripts that re-validate and the per-domain script counts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "category": {"type": "string", "description": "kick | property-watch | property-compare | movement-delta | heartbeat-watchdog | time-delta | hook-trap | log-watch | instance-watch | rate-limit", "default": ""},
                "side": {"type": "string", "description": "client | server | shared", "default": ""},
                "query": {"type": "string", "description": "Optional evidence or script path substring.", "default": ""},
                "limit": {"type": "integer", "description": "Max findings (default 40, max 120).", "default": 40},
            },
        },
    },
    {
        "name": "get_interaction_surface",
        "description": "Query the AI Action & Control Surface: ready-to-call C->S remote entrypoints grouped by gameplay domain (Combat, Loot, Shop, Quest, Movement, Inventory) with live spy payloads and pitfall warnings, plus Input Keybinds -> Remotes, Frame/Tick loops, and Character/Humanoid/Camera physics mutators.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "domain": {"type": "string", "description": "Optional domain filter (Combat, Loot, Shop, Quest, Movement, Inventory, UI, General, or all).", "default": ""},
                "query": {"type": "string", "description": "Optional remote, keybind, physics property, or script substring filter.", "default": ""},
                "limit": {"type": "integer", "description": "Max items per section (default 30, max 80).", "default": 30},
            },
        },
    },
]


_CONSOLIDATED = {
    "get_remote_protocol": "get_protocol(kind=remote)",
    "get_packet_protocol": "get_protocol(kind=packet)",
    "trace_dependencies": "trace(mode=dependencies)",
    "find_remote_callers_deep": "trace(mode=callers)",
    "analyze_impact": "trace(mode=impact)",
    "find_shortest_path": "trace(mode=path)",
    "find_symbol": "search(mode=symbol)",
    "search_scripts": "search(mode=text)",
    "get_script_dossier": "get_script(view=dossier)",
    "read_script_lines": "get_script(view=lines)",
    "inspect_data_table": "get_script(view=data)",
    "render_subgraph": "trace(mode=subgraph)",
    "get_mechanics": "lookup(section=mechanics)",
    "get_execution_flows": "lookup(section=flows)",
    "get_state_bus": "lookup(section=state_bus)",
    "get_classes": "lookup(section=classes)",
    "get_ui_map": "lookup(section=ui)",
    "get_interaction_surface": "lookup(section=surface)",
    "get_runtime_snapshot": "lookup(section=runtime)",
    "get_decompile_health": "lookup(section=health)",
    "get_feature_clusters": "get_game_brain(featureClusters)",
    "get_update_diff": "get_game_brain(changesSinceLastExport)",
}

# lookup(section=...) -> (legacy tool, its filter argument or None, its default limit)
_LOOKUP_SECTIONS = {
    "mechanics": ("get_mechanics", "category", 30),
    "flows": ("get_execution_flows", None, 25),
    "state_bus": ("get_state_bus", None, 30),
    "classes": ("get_classes", None, 30),
    "ui": ("get_ui_map", None, 30),
    "surface": ("get_interaction_surface", "domain", 30),
    "runtime": ("get_runtime_snapshot", "kind", 20),
    "health": ("get_decompile_health", None, 30),
    "areas": ("get_areas", None, 40),
    "features": ("get_features", None, 20),
    "animation": ("get_animation_hooks", None, 40),
    "keybinds": ("get_keybinds", None, 40),
    "prompts": ("get_prompts", None, 40),
    "items": ("get_item_matrix", None, 40),
}

_COMPOSITE_TOOLS = [
    {
        "name": "get_protocol",
        "description": "Network protocol lookup. kind=remote: RemoteEvent/Function/Bindable senders, one merged per-direction `signature` (observed > static/usage > literal; `signatureSources` O/S/U/L/A/?, A = slot never sent), commands, handlers, spy samples; untyped=true lists only remotes with unresolved argument slots and says why (`unknownReason`, totals in `unknownReasons`); S->C items carry `listener` {static, runtime}; `payloadKeys`/`payloadSignature` name the keys of table payloads per slot; `clientPacing`/`pacing` give the game's own client send pace (known safe, NOT the server limit) and `liveTiming`/`observedVsClient` the measured pace when outgoing capture ran. kind=packet: binary buffer packets (Blink/ByteNet/Zap/custom) as PacketID -> event -> direction -> field schema.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["remote", "packet"], "default": "remote"},
                "query": {"type": "string", "description": "Remote/command substring, or packet name/namespace/id.", "default": ""},
                "direction": {"type": "string", "description": "kind=packet only: C->S, S->C, both.", "default": ""},
                "limit": {"type": "integer", "default": 10},
                "untyped": {"type": "boolean", "description": "kind=remote only: only remotes with typedSlots + absentSlots < totalSlots, busiest first, with `unknownReasons` (why the slots are unknown).", "default": False},
            },
        },
    },
    {
        "name": "trace",
        "description": "Graph tracing. mode=dependencies: N-hop requires/requiredBy. mode=callers: deep remote callers. mode=impact: blast radius of changing a script. mode=path: shortest path from query to target with scriptId/line per step. Falls back to undirected traversal if needed; reversed steps do not imply causality. mode=subgraph: N-hop neighborhood as compact arrows, Mermaid or JSON (format, max_nodes).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["dependencies", "callers", "impact", "path", "subgraph"], "default": "dependencies"},
                "query": {"type": "string", "description": "Script/remote name, logical path or id (source for mode=path)."},
                "target": {"type": "string", "description": "mode=path only: destination.", "default": ""},
                "depth": {"type": "integer", "default": 2},
                "direction": {"type": "string", "description": "mode=impact: upstream | downstream | both.", "default": "both"},
                "max_hops": {"type": "integer", "default": 6},
                "undirected": {"type": "boolean", "default": False},
                "include_libraries": {"type": "boolean", "default": False},
                "format": {"type": "string", "enum": ["compact", "mermaid", "json"], "description": "mode=subgraph only.", "default": "compact"},
                "max_nodes": {"type": "integer", "description": "mode=subgraph only.", "default": 24},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search",
        "description": "Find code. mode=symbol: exported function/module symbols by name. mode=text: regex/text search over readable scripts with line hits.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["symbol", "text"], "default": "symbol"},
                "query": {"type": "string", "description": "Symbol name, or pattern for mode=text."},
                "limit": {"type": "integer", "default": 25},
                "ignore_case": {"type": "boolean", "default": True},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_script",
        "description": "One script. view=dossier: structured summary (requires, remotes, exports, health, domain). view=lines: exact source line range. view=data: top-level key/value entries of a pure-data ModuleScript (key_filter, limit).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": ["dossier", "lines", "data"], "default": "dossier"},
                "query": {"type": "string", "description": "Script name, logical path or id."},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer", "default": 80},
                "key_filter": {"type": "string", "description": "view=data only: substring filter on keys or scalar fields.", "default": ""},
                "limit": {"type": "integer", "description": "view=data only: max entries (default 30).", "default": 30},
            },
            "required": ["query"],
        },
    },
]

_COMPOSITE_TOOLS.append({
    "name": "lookup",
    "description": "Read one precomputed section of the game reference, filtered by query. section=mechanics: tags, attributes, keybinds, loops, signals, marketplace IDs, services, data tables (filter: that category). flows: execution flows. state_bus: attribute/tag writers, readers, listeners. classes: OOP metatable classes. ui: ScreenGui -> button -> script -> remote. surface: interaction surface (filter: domain). runtime: gameContext captured at export (filter: modules|config|attributes|connections|scripts|all). health: decompile coverage, provenance, low-readability scripts. areas: coverage map per area (network, UI, state, player data, ECS...) and detected libraries with versions. features: named game systems (Shop, Combat ...) across client and server with triggers, remotes and button -> remote -> server handler chains; a query naming one system returns it whole with a Mermaid diagram. keybinds: input actions, keys, state, handler spans and downstream remotes/attributes. prompts: ProximityPrompts (path, action/object text, key, hold seconds, handler file:line, remote/attr effect, Kind = ClientHoldTween|ServerChannelled|Instant|?). animation: GetMarkerReachedSignal / KeyframeReached hooks (script, line, marker, animation, first remote or call in the handler). items: per-item/weapon config matrices discovered by shared field schema.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "section": {"type": "string", "enum": list(_LOOKUP_SECTIONS)},
            "query": {"type": "string", "description": "Optional substring filter.", "default": ""},
            "filter": {"type": "string", "description": "mechanics: category; surface: domain; runtime: kind. Ignored elsewhere.", "default": ""},
            "limit": {"type": "integer", "description": "Max items (section default when omitted)."},
        },
        "required": ["section"],
    },
})

_BRAIN_TOOLS = [
    {
        "name": "get_feature_brief",
        "description": "One-shot synthesis for any feature/action question (e.g. 'dash', 'Shop', a button, remote, packet or script name): matching named systems, action chains (trigger -> client send -> remote(payload) -> server handler -> effects), remotes with senders/listeners, binary packets, execution and live flows, State Bus keys, anti-cheat findings touching it, live runtime module snapshots, and a few source slices. Bounded by budget_bytes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Feature, remote, command, packet, attribute or script substring (case-insensitive)."},
                "budget_bytes": {"type": "integer", "description": "Max JSON size of the reply, clamped to 2000..16000 (default 8000).", "default": 8000},
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_runtime_snapshot",
        "description": "Read-only view of live gameContext captured by the in-game exporter: runtime module config snapshots, config Values, Roblox attributes, active getconnections/remote bindings, loaded modules and running scripts.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional substring filter.", "default": ""},
                "kind": {"type": "string", "enum": ["modules", "config", "attributes", "connections", "scripts", "all"], "default": "all"},
                "limit": {"type": "integer", "description": "Max items per section (1..80, default 20).", "default": 20},
            },
        },
    },
    {
        "name": "get_live_status",
        "description": "Live Mode status of this MCP server: mode (live|static), current generation, active workspace folder, script/remote counts, number of hot reloads, the latest live-diff.md text (what changed since the previous generation), `listeners` (S->C remotes by runtime listener state seen by Observe: present|none|released|unknown), `liveTiming` {remotes, sends, fasterThanClient} (remotes with measured outgoing send timing), and `agent` (in-game probe agent connected, placeId, capabilities).",
        "inputSchema": {"type": "object", "properties": {}},
    },
]

_LIVE_TOOLS = [
    {
        "name": "live_inspect",
        "description": "Live probe: inspect an Instance in the running game by path (class, attributes, tags, key props, children, `static` cross-reference); module=true snapshots a loaded ModuleScript. `find` searches under path (default whole game) by name, class, attribute or tag, e.g. Models with ProtectFromPlayers=true.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "e.g. ReplicatedStorage/Remotes/Action or game.Players.<LocalPlayer>.PlayerGui."},
                "depth": {"type": "integer", "description": "Child levels 0..3 (default 1).", "default": 1, "minimum": 0, "maximum": 3},
                "module": {"type": "boolean", "description": "Also snapshot the ModuleScript's return value (loaded modules only).", "default": False},
                "find": {
                    "type": "object",
                    "description": "Search mode (read-only). All given filters must match; at least one of name, className, attribute, tag.",
                    "properties": {
                        "name": {"type": "string", "description": "Case-insensitive substring of Instance.Name."},
                        "className": {"type": "string", "description": "Class or base class (IsA), e.g. Model, BasePart."},
                        "attribute": {"type": "string", "description": "Attribute that must be set."},
                        "attributeValue": {"type": ["string", "number", "boolean"], "description": "Exact attribute value (optional)."},
                        "tag": {"type": "string", "description": "CollectionService tag."},
                        "max": {"type": "integer", "description": "Max results 1..200 (default 50).", "default": 50, "minimum": 1, "maximum": 200},
                        "maxScan": {"type": "integer", "description": "Max instances scanned 1..50000 (default 20000).", "default": 20000, "minimum": 1, "maximum": 50000},
                    },
                },
            },
        },
    },
    {
        "name": "live_watch",
        "description": "Live probe: observe a remote (by name) or explicit targets for a few seconds: call counts, argument shapes, sample values, compared with the static protocol. outgoing=true (opt-in) also records client FireServer/InvokeServer arg TYPES via a __namecall hook (anti-cheat risk).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "remote": {"type": "string", "description": "Remote name; resolved through the static index. \"*\" (or targets=\"all\") sweeps every non-engine RemoteEvent for up to 30 s and persists type-only evidence for the next live generation."},
                "targets": {"type": "array", "maxItems": 10, "items": {"type": "object", "properties": {"path": {"type": "string"}, "kind": {"type": "string", "enum": ["event", "attribute", "value"]}, "name": {"type": "string"}}, "required": ["path", "kind"]}},
                "seconds": {"type": "integer", "description": "Window 1..15 (default 5); sweep (remote \"*\") 1..30 (default 10).", "default": 5, "minimum": 1, "maximum": 30},
                "outgoing": {"type": "boolean", "default": False, "description": "Opt-in. Hooks __namecall (hookmetamethod) to record client->server FireServer/InvokeServer argument types (never values); persisted as C->S evidence. Anti-cheat risk on games that detect metamethod hooks. Reports outgoingSupported/outgoingHook."},
                "sampleValues": {"type": "boolean", "default": False, "description": "Opt-in. Adds up to 5 masked value samples per remote and direction where the default reply has none: client->server (with outgoing=true) and the \"*\" sweep. Numbers, booleans, short strings, Enum names, Instance class+path, shallow tables; player names and UserIds masked. Reply only, never persisted."},
            },
        },
    },
    {
        "name": "live_verify",
        "description": "Live probe: compare static remote inventory with the running game: missingAtRuntime, newAtRuntime, and unresolved static call sites whose string name now matches a runtime remote.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string", "description": "Optional path substring filter.", "default": ""}}},
    },
    {
        "name": "live_refresh_script",
        "description": "Live probe: decompile one script in the running game now and diff it against the exported source (changed, exported/live hash, unified diff <=120 lines).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Runtime path of the script."},
                "name": {"type": "string", "description": "Static script name or logical path (used when path is omitted)."},
                "forceDiff": {"type": "boolean", "description": "Include the text diff even when bytecode is unchanged.", "default": False},
            },
        },
    },
    {
        "name": "live_observe",
        "description": "Live probe: passive observer of server->client remote argument TYPES (never values) while the user plays. on=true/false switches it; status_only reads {active, supported, observed, skippedNoListener, events, linesWritten, droppedByCap, lastFlush}. Connects only to remotes the game already listens to.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "on": {"type": "boolean", "description": "true starts the observer (needs executor getconnections), false stops it and flushes the final evidence."},
                "status_only": {"type": "boolean", "default": False, "description": "Only report the observer status; change nothing."},
            },
        },
    },
]

# Visible tools: everything not folded into a composite, plus the composites. Folded names stay callable (deprecated aliases).
MCP_TOOLS = [t for t in _ALL_TOOLS + _COMPOSITE_TOOLS + _BRAIN_TOOLS + _LIVE_TOOLS if t["name"] not in _CONSOLIDATED]
for _tool in MCP_TOOLS:
    _tool["annotations"] = {"readOnlyHint": True, "openWorldHint": _tool["name"].startswith("live_")}

# Integer bounds mirror the clamps the index methods apply (default clamp 80/4/10/60; overrides below).
_LIMIT_MAX_OVERRIDES = {
    "get_mechanics": 100, "get_execution_flows": 100, "get_feature_clusters": 100, "get_remote_protocol": 100,
    "find_symbol": 100, "search_scripts": 100, "search": 100, "get_protocol": 100, "get_anti_cheat_map": 120, "lookup": 100,
}
_DEPTH_MAX_OVERRIDES = {"trace": 5, "analyze_impact": 5}
_BOUND_DEFAULTS = {"limit": 80, "depth": 4, "max_hops": 10, "max_nodes": 60}
for _tool in _ALL_TOOLS + _COMPOSITE_TOOLS + _BRAIN_TOOLS:
    for _pname, _pschema in _tool["inputSchema"].get("properties", {}).items():
        if _pname in _BOUND_DEFAULTS and _pschema.get("type") == "integer":
            _pschema["minimum"] = 1
            if _pname == "limit":
                _pschema["maximum"] = _LIMIT_MAX_OVERRIDES.get(_tool["name"], _BOUND_DEFAULTS["limit"])
            elif _pname == "depth":
                _pschema["maximum"] = _DEPTH_MAX_OVERRIDES.get(_tool["name"], _BOUND_DEFAULTS["depth"])
            else:
                _pschema["maximum"] = _BOUND_DEFAULTS[_pname]

MAX_RESPONSE_BYTES = 24000
# Heavy list-style tools accept budget_bytes (default 12000, 2000..60000) and shrink via index.fit_to_budget,
# least relevant to the call's query first.
_BUDGETED_TOOLS = frozenset({
    "get_mechanics", "get_state_bus", "get_ui_map", "get_interaction_surface", "get_protocol", "get_game_brain",
    "get_remote_protocol", "get_packet_protocol", "lookup",
})
for _tool in _ALL_TOOLS + _COMPOSITE_TOOLS:
    if _tool["name"] in _BUDGETED_TOOLS:
        _tool["inputSchema"].setdefault("properties", {})["budget_bytes"] = {
            "type": "integer",
            "description": "Max JSON size of the reply (default 12000, min 2000, max 60000). Items least relevant to query are cut first; a trimmed reply lists omitted counts and omittedNames to refetch via query.",
            "default": BUDGET_DEFAULT_BYTES, "minimum": 2000, "maximum": 60000,
        }
_BUDGET_HINT = "Response was trimmed; pass a narrower query or smaller limit (or a more specific mode/view) to see more."


def _json_bytes(value) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _longest_list(root):
    """(parent, key, length) of the longest list with >1 items; ties go to the first in sorted-key walk order."""
    best = None
    stack = [(None, None, root)]
    while stack:
        parent, key, node = stack.pop()
        if isinstance(node, list):
            if len(node) > 1 and (best is None or len(node) > best[2]):
                best = (parent, key, len(node))
            children = [(node, i, v) for i, v in enumerate(node) if isinstance(v, (list, dict))]
        elif isinstance(node, dict):
            children = [(node, k, node[k]) for k in sorted(node, key=str) if isinstance(node[k], (list, dict))]
        else:
            continue
        stack.extend(reversed(children))  # pop in original (sorted) order
    return best


def _truncate_strings(node, cap: int):
    stack = [node]
    while stack:
        cur = stack.pop()
        items = enumerate(cur) if isinstance(cur, list) else (list(cur.items()) if isinstance(cur, dict) else ())
        for k, v in list(items):
            if isinstance(v, str):
                if len(v) > cap:
                    cur[k] = v[:cap] + "\u2026"
            elif isinstance(v, (list, dict)):
                stack.append(v)


def _fit_budget(data, max_bytes: int = MAX_RESPONSE_BYTES):
    """Return `data` unchanged when it fits; otherwise a trimmed deep copy carrying a `_budget` note."""
    original = _json_bytes(data)
    if original <= max_bytes:
        return data
    import copy
    note = {"truncated": True, "originalBytes": original, "maxBytes": max_bytes, "hint": _BUDGET_HINT}
    target = max_bytes - _json_bytes({"result": None, "_budget": note}) - 8
    size = original
    # Phase 1 (same decisions as repeatedly halving _longest_list, but one structure walk, a heap for the
    # longest list, copy-on-write along cut paths and delta size tracking).
    objs: list = []
    parents: list = []
    keys: list = []
    is_list: list = []
    lens: list = []
    cur: list = []
    owned: list = []
    heap: list = []
    stack = [(-1, None, data)] if isinstance(data, (list, dict)) else []
    while stack:
        par, key, node = stack.pop()
        idx = len(objs)
        objs.append(node)
        parents.append(par)
        keys.append(key)
        cur.append(node)
        owned.append(False)
        if isinstance(node, list):
            n = len(node)
            is_list.append(True)
            lens.append(n)
            if n > 1:
                heap.append((-n, idx))
            children = [(idx, i, v) for i, v in enumerate(node) if isinstance(v, (list, dict))]
        else:
            is_list.append(False)
            lens.append(0)
            children = [(idx, k, node[k]) for k in sorted(node, key=str) if isinstance(node[k], (list, dict))]
        stack.extend(reversed(children))
    heapq.heapify(heap)

    def own(i):
        if owned[i]:
            return
        p = parents[i]
        if p >= 0:
            own(p)
        c = cur[i]
        c = list(c) if is_list[i] else dict(c)
        cur[i] = c
        owned[i] = True
        if p >= 0:
            cur[p][keys[i]] = c

    while size > target and heap:
        negn, idx = heapq.heappop(heap)
        p, k = parents[idx], keys[idx]
        alive = True
        while p >= 0:  # a list cut earlier may have dropped an ancestor element
            if is_list[p] and k >= lens[p]:
                alive = False
                break
            k, p = keys[p], parents[p]
        if not alive:
            continue
        n = -negn
        m = (n + 1) // 2
        before = _json_bytes(cur[idx])
        new = cur[idx][:m]
        p = parents[idx]
        if p >= 0:
            own(p)
            cur[p][keys[idx]] = new
        cur[idx] = new
        owned[idx] = True
        lens[idx] = m
        size += _json_bytes(new) - before
        if m > 1:
            heapq.heappush(heap, (-m, idx))
    if not objs or not any(owned):
        holder = {"r": copy.deepcopy(data)}
    else:
        own(0)
        holder = {"r": cur[0]}
        if size > target:  # phases 2/3 mutate in place: give them a private deep copy
            holder = {"r": copy.deepcopy(cur[0])}
    for cap in (400, 120):  # phase 2: shorten long strings
        if size <= target:
            break
        _truncate_strings(holder, cap)
        size = _json_bytes(holder["r"])
    while size > target:  # phase 3: drop the largest remaining container
        root = holder["r"]
        if isinstance(root, dict):
            cands = [(k, v) for k, v in root.items() if isinstance(v, (list, dict))]
        elif isinstance(root, list):
            cands = [(i, v) for i, v in enumerate(root) if isinstance(v, (list, dict))]
        else:
            cands = []
        if not cands:
            holder["r"] = "<omitted: %d bytes>" % size
            break
        sized = [(_json_bytes(v), str(k), k) for k, v in cands]
        nbytes, _, key = max(sized, key=lambda t: (t[0], t[1]))
        root[key] = "<omitted: %d bytes>" % nbytes
        size = _json_bytes(root)
    out = holder["r"]
    if isinstance(out, dict):
        out["_budget"] = note
        return out
    return {"result": out, "_budget": note}


def _dispatch_tool(index: GameRefIndex, name: str, args: dict) -> dict:
    data = _dispatch_tool_raw(index, name, args)
    if name in _BUDGETED_TOOLS and isinstance(data, dict):
        data = fit_to_budget(data, args.get("budget_bytes", BUDGET_DEFAULT_BYTES), str(args.get("query", "") or ""))
    return data


def _lookup_target(args: dict) -> tuple:
    section = str(args.get("section", "") or "")
    if section not in _LOOKUP_SECTIONS:
        raise QueryError(f"Unknown lookup section: {section!r}; use one of: {', '.join(_LOOKUP_SECTIONS)}")
    return _LOOKUP_SECTIONS[section]


def _dispatch_tool_raw(index: GameRefIndex, name: str, args: dict) -> dict:
    if name == "lookup":
        legacy, filter_key, default_limit = _lookup_target(args)
        largs = {"query": args.get("query", ""), "limit": args.get("limit", default_limit)}
        if filter_key and str(args.get("filter", "") or ""):
            largs[filter_key] = args.get("filter")
        return _dispatch_legacy(index, legacy, largs)
    if name == "get_protocol":
        if str(args.get("kind", "remote")) == "packet":
            return _dispatch_legacy(index, "get_packet_protocol", {"query": args.get("query", ""), "direction": args.get("direction", ""), "limit": args.get("limit", 30)})
        return _dispatch_legacy(index, "get_remote_protocol", {"query": args.get("query", ""), "limit": args.get("limit", 10), "untyped": bool(args.get("untyped", False))})
    if name == "trace":
        mode = str(args.get("mode", "dependencies"))
        query = args.get("query", "")
        if mode == "callers":
            return _dispatch_legacy(index, "find_remote_callers_deep", {"query": query, "depth": args.get("depth", 3)})
        if mode == "impact":
            return _dispatch_legacy(index, "analyze_impact", {"query": query, "depth": args.get("depth", 3), "direction": args.get("direction", "both"), "include_libraries": args.get("include_libraries", False)})
        if mode == "subgraph":
            return _dispatch_legacy(index, "render_subgraph", {"query": query, "depth": args.get("depth", 2), "format": args.get("format", "compact"), "max_nodes": args.get("max_nodes", 24), "include_libraries": args.get("include_libraries", False)})
        if mode == "path":
            return _dispatch_legacy(index, "find_shortest_path", {"source": query, "target": args.get("target", ""), "max_hops": args.get("max_hops", 6), "undirected": args.get("undirected", False)})
        if mode != "dependencies":
            raise QueryError(f"Unknown trace mode: {mode}")
        return _dispatch_legacy(index, "trace_dependencies", {"query": query, "depth": args.get("depth", 2)})
    if name == "search":
        mode = str(args.get("mode", "symbol"))
        if mode == "text":
            return _dispatch_legacy(index, "search_scripts", {"pattern": args.get("query", ""), "limit": args.get("limit", 25), "ignore_case": args.get("ignore_case", True)})
        if mode != "symbol":
            raise QueryError(f"Unknown search mode: {mode}")
        return _dispatch_legacy(index, "find_symbol", {"query": args.get("query", ""), "limit": args.get("limit", 30)})
    if name == "get_script":
        view = str(args.get("view", "dossier"))
        if view == "data":
            return _dispatch_legacy(index, "inspect_data_table", {"script": args.get("query", ""), "key_filter": args.get("key_filter", ""), "limit": args.get("limit", 30)})
        if view == "lines":
            return _dispatch_legacy(index, "read_script_lines", {"script": args.get("query", ""), "start_line": args.get("start_line", 1), "end_line": args.get("end_line", 80)})
        if view != "dossier":
            raise QueryError(f"Unknown get_script view: {view}")
        return _dispatch_legacy(index, "get_script_dossier", {"script": args.get("query", "")})
    return _dispatch_legacy(index, name, args)


def _dispatch_legacy(index: GameRefIndex, name: str, args: dict) -> dict:
    if name == "get_game_brain":
        return index.get_game_brain()
    if name == "get_remote_protocol":
        return index.get_remote_protocol(str(args.get("query", "")), int(args.get("limit", 10)), bool(args.get("untyped", False)))
    if name == "trace_dependencies":
        return index.trace_dependencies(str(args.get("query", "")), int(args.get("depth", 2)))
    if name == "get_mechanics":
        return index.get_mechanics(str(args.get("category", "all")), str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "get_execution_flows":
        return index.get_execution_flows(str(args.get("query", "")), int(args.get("limit", 25)))
    if name == "find_symbol":
        return index.find_symbol(str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "search_scripts":
        return index.search_scripts(str(args.get("pattern", "")), int(args.get("limit", 25)), bool(args.get("ignore_case", True)))
    if name == "read_script_lines":
        return index.read_script_lines(str(args.get("script", "")), int(args.get("start_line", 1)), int(args.get("end_line", 80)))
    if name == "get_feature_clusters":
        return index.get_feature_clusters(int(args.get("limit", 16)))
    if name == "get_features":
        return index.get_features(str(args.get("query", "")), int(args.get("limit", 20)))
    if name == "find_remote_callers_deep":
        return index.find_remote_callers_deep(str(args.get("query", "")), int(args.get("depth", 3)))
    if name == "inspect_data_table":
        return index.inspect_data_table(str(args.get("script", "")), str(args.get("key_filter", "")), int(args.get("limit", 30)))
    if name == "get_state_bus":
        return index.get_state_bus(str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "get_classes":
        return index.get_classes(str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "get_script_dossier":
        return index.get_script_dossier(str(args.get("script", "")))
    if name == "get_decompile_health":
        return index.get_decompile_health(str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "render_subgraph":
        return index.render_subgraph(
            str(args.get("query", "")),
            int(args.get("depth", 2)),
            str(args.get("format", "compact")),
            int(args.get("max_nodes", 24)),
            bool(args.get("include_libraries", False)),
        )
    if name == "find_shortest_path":
        return index.find_shortest_path(
            str(args.get("source", "")),
            str(args.get("target", "")),
            int(args.get("max_hops", 6)),
            bool(args.get("undirected", False)),
        )
    if name == "analyze_impact":
        return index.analyze_impact(
            str(args.get("query", "")),
            int(args.get("depth", 3)),
            str(args.get("direction", "both")),
            bool(args.get("include_libraries", False)),
        )
    if name == "get_prompts":
        return index.get_prompts(str(args.get("query", "")), int(args.get("limit", 40)))
    if name == "get_item_matrix":
        return index.get_item_matrix(str(args.get("query", "")), int(args.get("limit", 40)))
    if name == "get_keybinds":
        return index.get_keybinds(str(args.get("query", "")), int(args.get("limit", 40)))
    if name == "get_animation_hooks":
        return index.get_animation_hooks(str(args.get("query", "")), int(args.get("limit", 40)))
    if name == "get_areas":
        return index.get_areas(str(args.get("query", "")), int(args.get("limit", 40)))
    if name == "get_ui_map":
        return index.get_ui_map(str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "get_update_diff":
        return index.get_update_diff(str(args.get("old_workspace", "")), bool(args.get("as_markdown", False)))
    if name == "get_interaction_surface":
        return index.get_interaction_surface(str(args.get("domain", "")), str(args.get("query", "")), int(args.get("limit", 30)))
    if name == "get_packet_protocol":
        return index.get_packet_protocol(str(args.get("query", "")), str(args.get("direction", "")), int(args.get("limit", 30)))
    if name == "get_anti_cheat_map":
        return index.get_anti_cheat_map(
            str(args.get("category", "")), str(args.get("side", "")), str(args.get("query", "")), int(args.get("limit", 40))
        )
    if name == "get_feature_brief":
        return index.get_feature_brief(str(args.get("query", "")), int(args.get("budget_bytes", 8000)))
    if name == "get_runtime_snapshot":
        return index.get_runtime_snapshot(str(args.get("query", "")), str(args.get("kind", "all")), int(args.get("limit", 20)))
    if name == "get_live_status":
        raise QueryError("get_live_status is served by the MCP server loop only")
    raise QueryError(f"Unknown tool: {name}")


def _read_mcp_message(stream) -> tuple[dict | None, str]:
    """Read one JSON-RPC message supporting both newline-delimited and Content-Length framing."""
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "jsonl"
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            return json.loads(stripped.decode("utf-8")), "jsonl"
        headers = {}
        line = raw_line
        while line and line.strip():
            decoded = line.decode("ascii", errors="replace")
            if ":" in decoded:
                k, v = decoded.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            line = stream.readline()
        length = int(headers.get("content-length", "0"))
        if length <= 0:
            continue
        payload = stream.read(length)
        if not payload:
            return None, "lsp"
        return json.loads(payload.decode("utf-8")), "lsp"


def _write_mcp_message(stream, msg: dict, framing: str) -> None:
    encoded = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if framing == "lsp":
        stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()




_GEN_RE = re.compile(r"^gen-\d{6}$")
_LIVE_DIFF_MAX_BYTES = 6000


def _stat_sig(path: Path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    # Atomic replacement may preserve both timestamp and size.
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _ref_dir_of(active: Path) -> Path:
    return active if active.name == "_ref" and (active / "graph.json").is_file() else active / "_ref"


def _close_index(index) -> None:
    try:
        if index is not None and index._db is not None:
            index._db.close()
    except Exception:
        pass


PREWARM_ENV = "POTASSIUM_MCP_PREWARM"
PREWARM_INTERVAL = 2.0


def _prewarm_enabled() -> bool:
    return os.environ.get(PREWARM_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


class _IndexHolder:
    """Owns the current GameRefIndex and hot-reloads it when the converted workspace (or live generation) changes.

    With prewarm on (the MCP server's default; POTASSIUM_MCP_PREWARM=0 turns it off), a daemon thread watches the same
    signature every PREWARM_INTERVAL seconds and builds the next index with graph.json and the typed graph already loaded.
    It only stages that index; the main thread swaps it in on its next get(), so self.index is only ever touched by one
    thread and nothing is written to stdout from the background."""

    def __init__(self, path: str | Path, prewarm: bool = False, prewarm_interval: float = PREWARM_INTERVAL):
        self.path = Path(os.path.abspath(str(path)))
        self.reloads = 0
        self.changed = False
        self.warm = False
        self._staged = None  # (signature, active, live, warm GameRefIndex) built by the prewarm thread
        self._staged_lock = threading.Lock()
        self._prewarm_thread = None
        self._stop = threading.Event()
        self._live: dict | None = None
        self._active: Path | None = None
        self.index: GameRefIndex | None = None
        self._sig = None
        self._ov_stat = self._ov_raw = self._ov_key = self._ov_active = None
        resolved = self._resolve()
        if resolved is None:
            raise QueryError(f"Invalid live-status.json under {self.path}")
        active, live = resolved
        self.index, self._active, self._live, self._sig = self._open_stable(active, live, self._signature(active, live))
        self._sync_overlay()
        if prewarm:
            self._prewarm_thread = threading.Thread(target=self._prewarm_loop, args=(prewarm_interval,), name="mcp-prewarm", daemon=True)
            self._prewarm_thread.start()

    def _open_stable(self, active, live, sig):
        # Never label an old SQLite handle with a newer snapshot's signature.
        # Retry once if publication overlapped opening the index.
        for attempt in range(2):
            try:
                index = GameRefIndex(active, fast=True)
            except (OSError, QueryError, ValueError):
                # A generation can be retired before its files are opened.
                resolved = self._resolve() if attempt == 0 else None
                if resolved is None or self._signature(*resolved) == sig:
                    raise
                active, live = resolved
                sig = self._signature(active, live)
                continue
            try:
                resolved = self._resolve()
                if resolved is None:
                    raise QueryError("Workspace status unavailable during index open")
                active, live = resolved
                current = self._signature(active, live)
            except Exception:
                _close_index(index)
                raise
            if sig == current:
                return index, active, live, sig
            _close_index(index)
            sig = current
        raise QueryError("Workspace changed repeatedly during index open")

    def _prewarm_once(self) -> bool:
        """Stage a fully loaded index for the current signature if neither the live index nor the staged one is warm for it."""
        resolved = self._resolve()
        if resolved is None:
            return False
        active, live = resolved
        sig = self._signature(active, live)
        if sig == self._sig and self.warm:
            return False
        with self._staged_lock:
            if self._staged is not None and self._staged[0] == sig:
                return False
        # fast=False loads graph.json directly without opening query.sqlite, avoiding Windows file locks on re-export.
        idx = GameRefIndex(active, fast=False)
        idx._typed_graph()
        if self._signature(active, live) != sig:  # files changed while loading: drop it, the next round retries
            _close_index(idx)
            return False
        with self._staged_lock:
            old, self._staged = self._staged, (sig, active, live, idx)
        if old is not None:
            _close_index(old[3])
        return True

    def _prewarm_loop(self, interval: float) -> None:
        while not self._stop.is_set():
            try:
                self._prewarm_once()
            except Exception:
                pass  # a half-written export: the main thread's own reload path still works
            self._stop.wait(interval)

    def close(self) -> None:
        """Stop the prewarm thread and close every index this holder opened (Windows cannot delete open files)."""
        self._stop.set()
        if self._prewarm_thread is not None:
            self._prewarm_thread.join(timeout=30)
        with self._staged_lock:
            staged, self._staged = self._staged, None
        if staged is not None:
            _close_index(staged[3])
        _close_index(self.index)

    def _take_staged(self, sig):
        with self._staged_lock:
            staged = self._staged
            if staged is None or staged[0] != sig:
                return None
            self._staged = None
        return staged[3]

    @property
    def is_live(self) -> bool:
        return self._live is not None

    def _resolve(self):
        """Return (active workspace path, live info or None), or None when live-status.json is unusable."""
        status_file = self.path / "live-status.json"
        if not status_file.is_file():
            return self.path, None
        try:
            data = json.loads(status_file.read_text(encoding="utf-8"))
            name = data["workspace"]
            if not isinstance(name, str) or not _GEN_RE.match(name):
                return None
            return self.path / name, {
                "generation": int(data.get("generation")) if data.get("generation") is not None else None,
                "scripts": int(data["scripts"]) if isinstance(data.get("scripts"), int) else None,
                "remotes": int(data["remotes"]) if isinstance(data.get("remotes"), int) else None,
                "liveEvidence": int(data["liveEvidence"]) if isinstance(data.get("liveEvidence"), int) else 0,
                "liveTiming": int(data["liveTiming"]) if isinstance(data.get("liveTiming"), int) and not isinstance(data.get("liveTiming"), bool) else 0,
                "evidenceRev": data["evidenceRev"] if isinstance(data.get("evidenceRev"), int) and not isinstance(data.get("evidenceRev"), bool) else None,
                "evidenceFolded": data["evidenceFolded"] if isinstance(data.get("evidenceFolded"), int) and not isinstance(data.get("evidenceFolded"), bool) else 0,
                "evidenceAt": data.get("evidenceAt") if isinstance(data.get("evidenceAt"), (int, float)) and not isinstance(data.get("evidenceAt"), bool) else None,
                "placeId": data.get("placeId"),
            }
        except Exception:
            return None

    def _signature(self, active: Path, live):
        ref = _ref_dir_of(active)
        # Live: the generation identifies the status; evidence-overlay writes rewrite live-status.json without a new generation.
        return (
            (active.name, live.get("generation")) if live is not None else None,
            _stat_sig(ref / "graph.json"),
            _stat_sig(ref / "query.sqlite"),
        )

    def get(self) -> GameRefIndex:
        try:
            resolved = self._resolve()
            if resolved is None:
                return self.index
            active, live = resolved
            sig = self._signature(active, live)
            warm = self._take_staged(sig)
            if sig == self._sig:
                self._live = live
                if warm is not None:  # same data, already loaded: swap without a reload notice
                    old, self.index, self.warm = self.index, warm, True
                    _close_index(old)
                self._sync_overlay()
                return self.index
            if warm is None:
                new, active, live, sig = self._open_stable(active, live, sig)
                if sig == self._sig:
                    _close_index(new)
                    self._live = live
                    self._sync_overlay()
                    return self.index
            else:
                new = warm
        except Exception:
            return self.index
        old = self.index
        self.index, self._sig, self._active, self._live = new, sig, active, live
        self.warm = warm is not None
        self._sync_overlay()
        self.reloads += 1
        self.changed = True
        _close_index(old)
        return self.index

    def _sync_overlay(self) -> None:
        """Hand the index the live-evidence overlay when it is newer than the generation's own snapshot. A stat per call; the file
        is parsed only when its (mtime, size) or the status revision changed."""
        live, active = self._live, None
        if live is not None:
            stat = _stat_sig(self.path / "live-evidence.json")
            key = (stat, live.get("evidenceRev"), live.get("evidenceFolded"), live.get("placeId"), live.get("generation"))
            if key != self._ov_key:
                self._ov_key, self._ov_active = key, None
                # Re-read too when the cached file is older than the status says: a rewrite of the same size within one
                # filesystem tick keeps (mtime, size) but changes the revision.
                cached_rev = self._ov_raw.get("rev") if isinstance(self._ov_raw, dict) else None
                if stat != self._ov_stat or cached_rev != live.get("evidenceRev"):
                    self._ov_stat, self._ov_raw = stat, None
                    try:
                        raw = json.loads((self.path / "live-evidence.json").read_text(encoding="utf-8"))
                        self._ov_raw = raw if isinstance(raw, dict) else None
                    except (OSError, ValueError):
                        self._ov_raw = None
                raw = self._ov_raw
                if raw is not None and isinstance(raw.get("rev"), int) and not isinstance(raw.get("rev"), bool) \
                        and isinstance(raw.get("argShapes"), list) and raw["rev"] > (live.get("evidenceFolded") or 0) \
                        and (raw.get("placeId") is None or live.get("placeId") is None or raw["placeId"] == live["placeId"]):
                    self._ov_active = {"rev": raw["rev"], "at": raw.get("at"), "shapes": raw["argShapes"],
                                       "listeners": raw["listenerState"] if isinstance(raw.get("listenerState"), list) else [],
                                       "timing": raw["timing"] if isinstance(raw.get("timing"), list) else []}
            active = self._ov_active
        if self.index is not None:
            self.index.set_overlay(active)

    def status(self) -> dict:
        live = self._live
        return {
            "mode": "live" if live is not None else "static",
            "generation": live.get("generation") if live else None,
            "workspace": self.index.workspace.name,
            "scripts": live.get("scripts") if live else None,
            "remotes": live.get("remotes") if live else None,
            "reloads": self.reloads,
        }


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _live_status(holder: _IndexHolder) -> dict:
    out = holder.status()
    if holder.is_live:
        diff, truncated = "", False
        try:
            data = (holder.path / "live-diff.md").read_bytes()
            if len(data) > _LIVE_DIFF_MAX_BYTES:
                data = data[:_LIVE_DIFF_MAX_BYTES]
                cut = data.rfind(b"\n")
                if cut > 0:
                    data = data[:cut]
                truncated = True
            diff = data.decode("utf-8", errors="ignore")
        except OSError:
            pass
        out["liveDiff"] = diff
        out["liveDiffTruncated"] = truncated
        carried = (getattr(holder, "_live", None) or {}).get("liveEvidence")
        out["liveEvidence"] = carried if isinstance(carried, int) and not isinstance(carried, bool) else 0
        out["evidenceRev"] = (holder._live or {}).get("evidenceRev")
        info = holder.index.overlay_info()
        if info is not None:
            out["evidenceOverlay"] = info
        try:
            out["listeners"] = holder.index.listener_counts()  # S->C remotes by runtime listener state (Observe)
        except Exception:
            pass
        try:
            timing = holder.index.timing_counts()  # opt-in outgoing capture: remotes with measured send timing
            if timing["remotes"]:
                out["liveTiming"] = timing
        except Exception:
            pass
        out["agent"] = live_probe.agent_status(holder)
    else:
        out["liveDiff"] = None
        out["agent"] = {"connected": False, "reason": live_probe.NOT_AVAILABLE}
        out["hint"] = 'Static workspace (no live-status.json). get_game_brain shows changesSinceLastExport; get_update_diff {"old_workspace": "<previous converted workspace>", "as_markdown": true} gives the full semantic diff.'
    return out


def _resource_listing(holder: _IndexHolder) -> list[dict]:
    """Every resource currently served: _ref/*.md (sorted) then live files. Each entry carries its real path."""
    entries: list[dict] = []
    ref = holder.index.ref
    try:
        names = sorted(p.name for p in ref.iterdir() if p.is_file() and p.suffix.lower() == ".md")
    except OSError:
        names = []
    for name in names:
        entry = {"uri": f"ref:///{name}", "name": name, "mimeType": "text/markdown", "_path": ref / name}
        try:
            with open(ref / name, "rb") as fh:
                head = fh.read(200).decode("utf-8", errors="replace")
            for line in head.splitlines():
                if line.startswith("#"):
                    entry["description"] = line.lstrip("#").strip()
                    break
        except OSError:
            pass
        entries.append(entry)
    path_map = ref / "PATH-MAP.tsv"
    if path_map.is_file() and not path_map.is_symlink():
        entries.append({"uri": "ref:///PATH-MAP.tsv", "name": "PATH-MAP.tsv", "mimeType": "text/tab-separated-values",
                        "description": "One row per script: roblox_path, readable_path, src_path, class, lines", "_path": path_map})
    if holder.is_live:
        if (holder.path / "live-diff.md").is_file():
            entries.append({"uri": "live:///live-diff.md", "name": "live-diff.md", "mimeType": "text/markdown", "_path": holder.path / "live-diff.md"})
        if (holder.path / "live-status.json").is_file():
            entries.append({"uri": "live:///live-status.json", "name": "live-status.json", "mimeType": "application/json", "_path": holder.path / "live-status.json"})
    return entries


_SECTION_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_PAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.md$")


def _ref_sections(holder: _IndexHolder) -> list[str]:
    """Sorted _ref subdirectories holding at least one *.md page (excluding readable/)."""
    out: list[str] = []
    try:
        for d in holder.index.ref.iterdir():
            if d.name == "readable" or not _SECTION_RE.match(d.name) or not d.is_dir():
                continue
            try:
                if any(p.suffix == ".md" and p.is_file() for p in d.iterdir()):
                    out.append(d.name)
            except OSError:
                continue
    except OSError:
        return []
    return sorted(out)


def _resource_templates(holder: _IndexHolder) -> list[dict]:
    sections = ", ".join(_ref_sections(holder)) or "none"
    return [{
        "uriTemplate": "ref:///{section}/{page}",
        "name": "ref-section-page",
        "title": "Paginated _ref sub-page",
        "mimeType": "text/markdown",
        "description": f"Paginated _ref sub-pages linked from the top-level pages. Sections: {sections}. Example: ref:///unresolved/list-1.md",
    }]


def _section_page_path(holder: _IndexHolder, uri: str) -> Path | None:
    """Resolve ref:///<section>/<page> to a safe regular file, or None."""
    prefix = "ref:///"
    if not uri.startswith(prefix) or ".." in uri:
        return None
    parts = uri[len(prefix):].split("/")
    if len(parts) != 2:
        return None
    section, page = parts
    if section == "readable" or not _SECTION_RE.match(section) or not _PAGE_RE.match(page):
        return None
    try:
        ref = holder.index.ref.resolve()
        sec_dir = (ref / section).resolve()
        if sec_dir.parent != ref or not sec_dir.is_dir():
            return None
        path = sec_dir / page
        if not path.is_file() or path.resolve().parent != sec_dir:
            return None
        return path
    except OSError:
        return None


def _j(value) -> str:
    return json.dumps(value, ensure_ascii=False)


_PROMPTS = [
    {
        "name": "audit-anticheat",
        "title": "Audit anti-cheat",
        "description": "Map client/server integrity checks, runtime hooks and which server scripts re-validate.",
        "arguments": [{"name": "focus", "description": "Optional anti-cheat category or script substring.", "required": False}],
    },
    {
        "name": "onboard-game",
        "title": "Onboard to this game",
        "description": "Fast orientation: architecture, live status, features, protocols and integrity checks.",
        "arguments": [],
    },
    {
        "name": "patch-diff",
        "title": "Diff a game update",
        "description": "Find what changed since the previous version and explain impact per remote/script.",
        "arguments": [{"name": "old_workspace", "description": "Optional path to the previous converted workspace.", "required": False}],
    },
    {
        "name": "reverse-feature",
        "title": "Reverse-engineer a feature",
        "description": "Trace one feature (action, shop, dash, remote or packet) from client input to server validation.",
        "arguments": [{"name": "feature", "description": "Feature, remote or packet name, e.g. \"dash\" or \"Shop\".", "required": True}],
    },
]


def _prompt_text(name: str, args: dict) -> str:
    def arg(key: str) -> str:
        return str(args.get(key) or "").strip()[:200]

    if name == "reverse-feature":
        f = arg("feature")
        steps = [
            f"1. get_feature_brief {_j({'query': f})} - one-shot map of remotes, packets, flows, anti-cheat and source slices.",
            f"2. If a remote is listed, get_protocol {_j({'kind': 'remote', 'query': f})}; for binary packets use get_protocol {_j({'kind': 'packet', 'query': f})}.",
            f"3. trace {_j({'mode': 'callers', 'query': f})} to find the UI/Input entry that fires it; trace {_j({'mode': 'impact', 'query': f})} for blast radius.",
            f"4. get_script {_j({'view': 'lines', 'query': '<script from step 1>', 'start_line': 1, 'end_line': 80})} for the exact cited lines (sender, then server listener).",
            "5. Answer with: what the client sends (args, trigger), what the server validates, which anti-cheat checks touch it, and mark everything you did not see in source as [RUNTIME-ONLY] or unverified.",
        ]
        return f"Reverse-engineer the feature {_j(f)} using these exact calls:\n" + "\n".join(steps)
    if name == "onboard-game":
        steps = [
            "1. get_game_brain {} - architecture, hubs, top remotes, named game systems (`features`).",
            '2. lookup {"section":"features","query":"<system from step 1>"} - one system: client/server scripts, triggers, button -> remote -> server handler chains, diagram.',
            "3. get_live_status {} - is a Live Mode generation active, and what changed.",
            '4. Read resource ref:///AGENT-QUICKSTART.md (resources/read).',
            '5. get_protocol {"kind":"remote","limit":10} and get_protocol {"kind":"packet","limit":10} - network surface.',
            "6. get_anti_cheat_map {} - integrity checks and server validators.",
            "7. Summarize: genre/core loop, main features, network model, integrity model, and what to inspect next.",
        ]
        return "Onboard to this game with these exact calls:\n" + "\n".join(steps)
    if name == "audit-anticheat":
        focus = arg("focus")
        ac_args = {"category": focus} if focus in {"kick", "property-watch", "property-compare", "movement-delta", "heartbeat-watchdog", "time-delta", "hook-trap", "log-watch", "instance-watch", "rate-limit"} else ({"query": focus} if focus else {})
        steps = [
            f"1. get_anti_cheat_map {_j(ac_args)} - findings with script:line evidence and serverValidators.",
            '2. lookup {"section":"runtime","filter":"connections"} - which checks are actually connected at runtime.',
            f"3. trace {_j({'mode': 'impact', 'query': '<each server validator>'})} - what each validator protects.",
            f"4. get_script {_j({'view': 'lines', 'query': '<finding script>', 'start_line': 1, 'end_line': 80})} around each cited line.",
            "5. Report per check: side, trigger, punishment, how a client could be affected; label unverified items.",
        ]
        return (f"Audit anti-cheat (focus {_j(focus)}) with these exact calls:\n" if focus else "Audit anti-cheat with these exact calls:\n") + "\n".join(steps)
    if name == "patch-diff":
        old = arg("old_workspace")
        first = (
            f"1. get_update_diff {_j({'old_workspace': old, 'as_markdown': True})} - semantic diff against the previous workspace."
            if old else
            '1. get_live_status {} in Live Mode (read liveDiff); otherwise get_game_brain {} (read changesSinceLastExport), and for balance-value and command diffs get_update_diff {"old_workspace": "<previous converted workspace>", "as_markdown": true}.'
        )
        steps = [
            first,
            f"2. get_feature_brief {_j({'query': '<each changed remote or script>'})} for every added/changed remote and script.",
            "3. Summarize added/removed remotes and commands, changed balance values, and new anti-cheat checks.",
        ]
        return "Explain what changed in this game update with these exact calls:\n" + "\n".join(steps)
    raise _RpcError(-32602, f"Unknown prompt: {name}")


def _get_prompt(params: dict) -> dict:
    name = str(params.get("name", ""))
    spec = next((p for p in _PROMPTS if p["name"] == name), None)
    if spec is None:
        raise _RpcError(-32602, f"Unknown prompt: {name}")
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        raise _RpcError(-32602, "Prompt arguments must be an object")
    for a in spec["arguments"]:
        if a["required"] and not str(args.get(a["name"]) or "").strip():
            raise _RpcError(-32602, f"Missing required argument: {a['name']}")
    text = _prompt_text(name, args)
    return {"description": spec["description"], "messages": [{"role": "user", "content": {"type": "text", "text": text}}]}


def serve_mcp(workspace: str | Path) -> int:
    holder = _IndexHolder(workspace, prewarm=_prewarm_enabled())
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    initialized = False
    refreshing = {"tools/call", "resources/list", "resources/read", "prompts/get"}

    while True:
        try:
            req, framing = _read_mcp_message(stdin)
        except Exception as err:
            sys.stderr.write(f"MCP read error: {err}\n")
            sys.stderr.flush()
            holder.close()
            return 1
        if req is None:
            holder.close()
            return 0
        method = req.get("method")
        req_id = req.get("id")
        params = req.get("params") or {}
        if req_id is None:
            # JSON-RPC notification (no response expected).
            if method == "notifications/initialized":
                initialized = True
            continue
        try:
            index = holder.index
            if method in refreshing:
                index = holder.get()
                if holder.changed:
                    holder.changed = False
                    if initialized:
                        _write_mcp_message(stdout, {"jsonrpc": "2.0", "method": "notifications/resources/list_changed"}, framing)
            if method == "initialize":
                wanted = str(params.get("protocolVersion", ""))
                result = {
                    "protocolVersion": wanted if wanted in SUPPORTED_PROTOCOL_VERSIONS else SUPPORTED_PROTOCOL_VERSIONS[0],
                    "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": True}, "prompts": {"listChanged": False}},
                    "serverInfo": {"name": "potassium-rojo-ref", "version": VERSION},
                    "instructions": SERVER_INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": MCP_TOOLS}
            elif method == "tools/call":
                tname = params.get("name", "")
                targs = params.get("arguments") or {}
                if tname == "get_live_status":
                    data = _live_status(holder)
                elif tname in live_probe.LIVE_TOOL_NAMES:
                    data = _fit_budget(live_probe.dispatch(tname, holder, index, targs), live_probe.LIVE_MAX_BYTES)
                else:
                    data = _dispatch_tool(index, tname, targs)
                    if tname == "get_feature_brief" and holder.is_live and isinstance(data, dict):
                        data["liveHint"] = "Verify against the running game: live_watch {remote}, live_inspect {path}, live_verify {query}."
                data = _fit_budget(data, max(MAX_RESPONSE_BYTES, clamp_budget_bytes(targs.get("budget_bytes")) if tname in _BUDGETED_TOOLS else 0))
                # Use compact JSON encoding to minimize LLM token consumption per MCP tool call.
                result = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}], "isError": False}
            elif method == "resources/list":
                result = {"resources": [{k: v for k, v in e.items() if k != "_path"} for e in _resource_listing(holder)]}
            elif method == "resources/templates/list":
                result = {"resourceTemplates": _resource_templates(holder)}
            elif method == "resources/read":
                uri = str(params.get("uri", ""))
                entry = next((e for e in _resource_listing(holder) if e["uri"] == uri), None)
                if entry is None:
                    sub = _section_page_path(holder, uri)
                    if sub is None:
                        raise _RpcError(-32002, f"Unknown resource: {uri}")
                    entry = {"_path": sub, "mimeType": "text/markdown"}
                try:
                    text = entry["_path"].read_text(encoding="utf-8", errors="replace")
                except OSError as err:
                    raise _RpcError(-32002, f"Resource unavailable: {uri}") from err
                result = {"contents": [{"uri": uri, "mimeType": entry["mimeType"], "text": text}]}
            elif method == "prompts/list":
                result = {"prompts": sorted(_PROMPTS, key=lambda p: p["name"])}
            elif method == "prompts/get":
                result = _get_prompt(params)
            else:
                _write_mcp_message(stdout, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}, framing)
                continue
            _write_mcp_message(stdout, {"jsonrpc": "2.0", "id": req_id, "result": result}, framing)
        except _RpcError as err:
            _write_mcp_message(stdout, {"jsonrpc": "2.0", "id": req_id, "error": {"code": err.code, "message": str(err)}}, framing)
        except Exception as err:
            if method == "tools/call":
                _write_mcp_message(stdout, {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": str(err)}], "isError": True}}, framing)
            else:
                _write_mcp_message(stdout, {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(err)}}, framing)
