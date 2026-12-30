# Export v3 backlog

Triaged against the code on 2026-12-13 (after Wave 18), using the live game, BSS, King Legacy
and an older user export (pre-Wave 13). Status: **done**, **partial**, **missing**.
Rules that apply to every item: top-level `_ref/*.md` pages stay <= 10,000 bytes (paginate
into sub-pages like `_ref/protocol/list-N.md`), all output sorted and timestamp-free, and
Live/exported values follow the privacy rule below.

## Privacy rule for values (blocks P1-5, P1-6 and the existing exporter previews)

Decision (user, 2026-12-13): approved. Raw values are not stored; domain summaries replace them.

Never store raw runtime values. Per attribute or payload slot, emit the type plus a bounded
domain summary:

- enum-like strings (<= 8 distinct, <= 24 chars, not matching a username, UserId or free-text
  heuristic) as a value set; anything else as `<string>`;
- booleans as `true`, `false` or `both`;
- numbers and Roblox structs are game values, not personal data: print them in full
  (`Vector2(0.5, 0.2)`, `NumberRange(25, 50)`, `Color3(255, 78, 78)`), or as min/max when
  several values are summarized. Exception: UserId-like numbers are redacted;
- skip `DisplayName`, `Name`, `Owner*` keys, and redact UserIds inside key names
  (`Emptied<UserId>`);
- account names never appear in paths, folder names or markdown: the local player becomes
  `<LocalPlayer>`, other players `<OtherPlayer>` (deterministic mapping, so `--diff` stays clean).

**Known violations on current code (2026-12-13 count):** account names in about 1,900
markdown lines of the user export (rebuilt), 5,171 in King Legacy, 175 in BSS. They appear in
dotted paths (`Players.<name>.PlayerGui`), link targets, `readable/Players/<name>/` folders,
WORLD-TREE `Chars`/`Guis` nodes and `Humanoid attrs={Name=...}`. Only slash paths go through
`normalize_logical_path`.

**Known violation to fix first:** the exporter's attribute previews
(`Potassium Decompiler.luau` around lines 1001 and 1571) write string values up to 64 chars,
and a real DisplayName reached `WORLD-TREE` in a user export.

## Items

| # | Item | Status | What is missing | Exporter change | Effort |
|---|---|---|---|---|---|
| P0-1 | Clone dedup with `clones: N` | PARTIAL | `readable/`, PATH-MAP and DATA-SCHEMAS still list clones; no `clones: N` on the canonical node | no | M |
| P0-2 | `_ref/KEYBINDS.md` | IN PROGRESS (branch `claude/keybinds`) | section lives inside INTERACTION-SURFACE and is cut at the budget on large games; `_G.Settings.Keybinds` and `Prompts.KeyCode` not extracted | no | S-M |
| P0-3 | `_ref/PROMPTS.md` | MISSING | no HoldDuration/GamepadOnlyHold/Checks parsing; needs a ClientHoldTween vs ServerChannelled rule | partial | M |
| P0-4 | `_ref/PATH-MAP.tsv` + service prefix for orphans | DONE | None (`render.py:path_map_tsv` and MCP resource) | no | S |
| P1-5 | `_ref/LIVE-ATTRIBUTES.md` | PARTIAL | Live `attributes` probe and MCP tool (only the exporter `privacyPreview` exists); must follow the privacy rule | yes | M-L |
| P1-6 | PROTOCOL real types + state payload samples | PARTIAL | `Instance<Class>` notation outside Remote Spy (`liveArgShapes` is already fused) | Live only | S / M |
| P1-7 | DATA-SCHEMAS truncation | DONE | None (`data_schemas.py:trim_balanced` and `dataschemas/schema-N.md`) | no | S |
| P1-8 | `_ref/WEAPON-ITEM-MATRIX.md` | DONE | None (`data_schemas.py:build_item_matrix`, `WEAPON-ITEM-MATRIX.md`, MCP `lookup(section="items")` & `get_feature_brief`) | no | M |
| P2-9 | `_ref/LIGHTING-FX.md` | MISSING | exporter reads only Value/Configuration under Lighting; needs property and Atmosphere/PostEffect capture | yes | M-L |
| P2-10 | `--merge-snapshots` | MISSING | merge layer for manifests and sources, conflict policy, `observedInPlaceIds` | no (Live needs a place tag) | L |
| P2-11 | `--install-mcp <parent-dir>` | DONE | None (`potassium_rojo_tui.rs:391`, DEV.md) | no | S |

## Engineering debt (review notes, 2026-12-13)

| Item | Verdict | Reason / next step |
|---|---|---|
| MCP tool surface and schema text too large for clients with small tool-schema budgets | DONE | Measured 2026-12-19: 14 tools, 14,870 B. Budget pinned by the `TOOLS_LIST_MAX_BYTES` test (16,000 B). `render.MCP_VISIBLE_TOOLS` stays pinned |
| Live-fusion helpers kept byte-identical in `potassium_ref_pkg/surface.py` and `potassium_ref_query_pkg/index.py` | ADOPT | Move them to one module embedded in both bundles (both lists in `dev/src/bin/tui/reference.rs`), import it from both packages and replace the parity test with an embed test |
| Live Mode rebuilds the whole graph (~40 s) when new scripts arrive | DEFERRED | Already evaluated (see AGENTS.md: incremental `build_graph`); real incrementality needs a dependency-graph rewrite of the resolve passes. A cheaper option is to coalesce new-script rebuilds behind a longer debounce |
| Cross-file arg typing through ModuleScript/`require`/OOP wrappers | REJECTED unless new evidence | Wave 14 typed 0 extra slots on 3 games (branch `claude/wave14-rejected`); re-open only after classifying unknown slots on 2+ games shows this shape |
| `packets.py` misses hand-written buffer codecs | NEEDS AUDIT | No measured impact yet; count undecoded buffer remotes on 2+ games before designing rules |
| Stale `Release.ps1 -SourceRoot` path in AGENTS.md | DONE | Fixed with Wave 19 |

## Review findings (user, 2026-12-13), checked on current code

| # | Status | Finding | On current code | Cause | Exporter | Effort |
|---|---|---|---|---|---|---|
| R1 | DONE (tiers missing) | ANTI-CHEAT-MAP noise and a `Server` column that is always 0 | partly: clone repeats gone (459 -> 247); filters drop it to 45 (live 331 -> 58, BSS 210 -> 14, KL 959 -> 166); real `Kick` enforcement is about 1 per game | `anticheat.py:build_anti_cheat_map` never marks a finding as server; the header counts ModuleScripts | no | S counter/filters, M confidence tiers (keep a collapsed low-confidence count) |
| R2 | DONE | Struct attribute values missing; attributes cut A-Z | yes | `data_schemas.py:render_world_tree_markdown` `[:18]`, `render.py:_fmt_attr_map` `[:14]`; exporter `safeAttributePreview` returns `typeof()` for structs; WORLD-TREE is at 9,880/10,000 bytes | yes (struct formatting) | S render (prefix groups, `_ref/worldtree/attrs-N.md`), S-M exporter |
| R3 | PARTIAL | `RegisterKeybind` wrappers and the `_G`/`shared` state bus | yes | no extractor for keybind wrappers; `_G.X` writes only resolve calls (`analyzer.py` ~345-390) | no | M (registrations: user export 42; `_G` keys written 14/65/0) |
| R4 | MISSING | BindableEvent two-hop flows, tag provenance, RemoteFunction returns, unresolved `OnClientInvoke` | yes | bindables found by name (`Instance.new` + `.Name`, then `FindFirstChild`); `surface.py` ~443 drops tag lines; the exporter's `getfenv` gives no script for the invoke binding | invoke fallback only | join M-L (per-handler scope), provenance S-M, return types M with low value (about 2 typable sites per game) |
| R5 | DONE | HTML entities and account names | entities inside code spans already fixed (`model.py:fix_code_spans`); still outside code (107-210 lines per game); names: see the privacy rule | dotted paths and WORLD-TREE skip `normalize_logical_path` | worldTree name skip | S entities, M names |
| R6 | PARTIAL | PartCache junk in WORLD-TREE; PlayerStorage and LootTable archetypes missing | yes | `Debris/Guns` (1,500 children) leads the page; `worldTree` is Workspace-only; no part positions | PlayerStorage, positions | S collapse by child count/name, M exporter |
| R7 | PARTIAL | UI buttons without paths; no SurfaceGui/BillboardGui readouts | yes | `render.py` ~521 prints text only though `uiButtons[].path` exists; UI snapshot covers PlayerGui/StarterGui only | readouts | S paths, M readouts (text redacted) |
| R8 | IN PROGRESS (PR #63, `animhooks.py`) | No animation event hooks table | yes | no `GetMarkerReachedSignal`/`KeyframeReached` handling | no | S table (user export 13 marker hooks, KL 2, BSS 0), M downstream links |

## Wave 20 analyzer half (done)

Account names are normalized once in `Export.__init__` (`privacy.py`: `<LocalPlayer>` / `<OtherPlayer>`) and scrubbed
again on every text write; attribute previews are redacted (`redact_attr_*`); R1, R2, R5, R6, R7, P0-4 and P1-7 are
implemented (P0-4 and P1-7 now **done**). Orphan root scripts live under `readable/_Unparented/` (their real service is unknown).

## Wave 20 privacy: accepted residuals (2026-12-14)

The exporter (`-- PRIVACY-BEGIN` block) and the analyzer (`potassium_ref_pkg/privacy.py`) replace account names, DisplayNames and known UserIds everywhere except in these cases, which were reviewed by Sonnet, GPT-6.2 Astra and Gemini 4 Neon (five rounds) and accepted:
- Names or known UserIds used as code identifiers or numeric literals inside a script's own code (for example a hard-coded admin id). Source is scrubbed only in strings and comments, so code never changes meaning.
- A name embedded with no boundary in an all-lowercase or ALL-CAPS word (`scorezorbak77bonus`), or directly followed by a lowercase letter (`Bobsled` rule).
- A fullwidth name matches only fullwidth text; the exporter does not match a decomposed (NFD) DisplayName (the analyzer does).
- A name directly after an unescaped backslash in source.
- DisplayNames on the stoplist (Luau keywords, Roblox globals and services, common words, under 3 characters) are not scrubbed in text; they still rename the Player object and its character. The stoplist exists in both halves, and `test_display_stoplist_matches_the_exporter` keeps them equal.
- Unknown digit runs (not a known UserId, not under an id-holder key or player-action prefix) are kept.
- Luau does not NFKC-normalize, so a name spelled with combining marks (e.g. `"\u{43}a\u{300}fe"` for `Càfe`) is masked in Python but not in Luau.
- Python `\d` matches Unicode digits, so fullwidth `３２１` is over-masked in Python and kept in Luau (the safe direction).
- Python NFKC reordering is near-quadratic on adversarial literals with thousands of combining marks (measured 0.018 / 0.066 / 0.252 s at n = 2k / 4k / 8k); Luau sorts matches and literals in O(N log N).

## Planned waves (after Wave 19)

1. **Privacy and hygiene** (analyzer only, all small): account-name normalization everywhere
   (privacy rule), exporter preview redaction, R5 entities, R1 server counter and filters,
   R7 button paths, R2 prefix grouping and sub-pages, R6 PartCache collapse, P0-4, P1-7,
   P2-11, P1-6 notation.
2. **Reference pages**: P0-1, P0-2 with R3 keybinds (`RegisterKeybind` + `BindAction` ->
   Action -> Key -> Handler -> Remote), R3 `_G`/`shared` bus, P0-3, R8 marker table.
3. **Static data and flow**: P1-8, R1 enforcement tiers, R4 handler-scoped tag provenance,
   R4 name-matched bindable join, the shared redaction/domain-summary helper.
4. **Exporter and Live capture**: P1-5, P1-6 payload shapes, P2-9, R2 struct formatting,
   R6 PlayerStorage and part positions, R7 world readouts, R4 `OnClientInvoke` fallback.
5. P2-10 `--merge-snapshots`. Last or skipped: R4 return-type inference.

## Status audit (2026-12-19)

Checked against origin/master `9031d37`. Statuses above come from this audit.

Verdant, old → current:

- WORLD-TREE: 9,880 → 9,183 B
- Anti-cheat findings: 459 → 54
- DATA-SCHEMAS: 9,756 → 7,905 B

Impact:

- Clones: King Legacy 493 of 1,650 (30%); Verdant 152 of 847.
- Prompts: King Legacy 119 references, 6 HoldDuration; Verdant 78 references, 11 HoldDuration.

Next five, ranked:

1. P0-3 PROMPTS.md (after P0-2 keybinds).
2. P0-1 clone dedup (after P0-2 keybinds).
3. Live rebuild debounce (no conflicts, S).
4. R1 enforcement tiers (no conflicts, M).
5. Live-fusion shared module (after P0-2 keybinds).
