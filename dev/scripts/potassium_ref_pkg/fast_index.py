"""Deterministic compact SQLite query cache (`_ref/query.sqlite`) for sub-100ms CLI queries.

Built from stdlib `sqlite3` with deterministic table creation, sorted insertion order,
and content-hash freshness checking (`graphSha256`, `graphSize`) so output bytes are
100% reproducible across repeated runs.
"""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import sqlite3

FAST_INDEX_SCHEMA_VERSION = 1


def _compact_json(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def write_query_sqlite(stage: Path, graph: dict, graph_bytes: bytes) -> Path:
    """Write a deterministic `_ref/query.sqlite` cache inside `stage`."""
    db_path = stage / "query.sqlite"
    if db_path.exists():
        db_path.unlink()

    graph_sha = hashlib.sha256(graph_bytes).hexdigest()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.executescript(
            """
            CREATE TABLE meta (
                k TEXT PRIMARY KEY,
                v TEXT NOT NULL
            );
            CREATE TABLE scripts (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_lower TEXT NOT NULL,
                logical_path TEXT NOT NULL,
                logical_lower TEXT NOT NULL,
                cls TEXT NOT NULL,
                readable TEXT NOT NULL,
                node_json TEXT NOT NULL,
                script_json TEXT NOT NULL
            );
            CREATE INDEX idx_scripts_name ON scripts(name_lower);
            CREATE INDEX idx_scripts_logical ON scripts(logical_lower);

            CREATE TABLE remotes (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                name_lower TEXT NOT NULL,
                logical_path TEXT NOT NULL,
                logical_lower TEXT NOT NULL,
                cls TEXT NOT NULL,
                remote_json TEXT NOT NULL,
                protocol_json TEXT
            );
            CREATE INDEX idx_remotes_name ON remotes(name_lower);
            CREATE INDEX idx_remotes_logical ON remotes(logical_lower);

            CREATE TABLE edges (
                idx INTEGER PRIMARY KEY,
                kind TEXT NOT NULL,
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                edge_json TEXT NOT NULL
            );
            CREATE INDEX idx_edges_kind_target ON edges(kind, target);
            CREATE INDEX idx_edges_kind_source ON edges(kind, source);

            CREATE TABLE module_calls (
                idx INTEGER PRIMARY KEY,
                symbol_lower TEXT NOT NULL,
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                call_json TEXT NOT NULL
            );
            CREATE INDEX idx_mc_symbol ON module_calls(symbol_lower);
            CREATE INDEX idx_mc_source ON module_calls(source);
            CREATE INDEX idx_mc_target ON module_calls(target);
            """
        )

        # Store top-level scalar/summary blobs deterministically
        meta_rows = [
            ("schemaVersion", str(FAST_INDEX_SCHEMA_VERSION)),
            ("graphSha256", graph_sha),
            ("graphSize", str(len(graph_bytes))),
            ("headerLines", str(int(graph.get("headerLines", 10)))),
        ]
        for key in (
            "actionMap",
            "animationHooks",
            "keybinds",
            "prompts",
            "antiCheat",
            "areas",
            "assetXrefs",
            "changes",
            "classes",
            "comparisonProvided",
            "comparisonSkipped",
            "comparisonSource",
            "dataSchemas",
            "itemMatrix",
            "decompileHealth",
            "dedup",
            "executionDomains",
            "featureClusters",
            "features",
            "flows",
            "hubs",
            "interactionSurface",
            "libraries",
            "limitations",
            "mechanics",
            "networkArchitecture",
            "packetEdges",
            "packetNote",
            "packets",
            "pitfalls",
            "protocol",
            "stateBus",
            "stats",
            "topCalledSymbols",
            "uiMap",
            "verifiedLiveFlows",
        ):
            if key in graph:
                meta_rows.append((key, _compact_json(graph[key])))
        meta_rows.sort(key=lambda kv: kv[0])
        conn.executemany("INSERT INTO meta(k, v) VALUES (?, ?)", meta_rows)

        nodes_by_id = {n["id"]: n for n in graph.get("nodes", [])}
        scripts_dict = graph.get("scripts", {})
        script_rows = []
        for sid in sorted(scripts_dict.keys()):
            node = nodes_by_id.get(sid)
            if not node:
                continue
            name = node.get("name", "")
            lp = node.get("logicalPath", "")
            script_rows.append((
                sid,
                name,
                name.lower(),
                lp,
                lp.lower(),
                node.get("class", ""),
                node.get("readableFile") or "",
                _compact_json(node),
                _compact_json(scripts_dict[sid]),
            ))
        conn.executemany(
            "INSERT INTO scripts(id, name, name_lower, logical_path, logical_lower, cls, readable, node_json, script_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            script_rows,
        )

        proto_by_id = {p["id"]: p for p in graph.get("protocol", []) if "id" in p}
        remote_rows = []
        for rem in sorted(graph.get("remotes", []), key=lambda r: r.get("id", "")):
            rid = rem.get("id", "")
            name = rem.get("name", "")
            lp = rem.get("logicalPath", "")
            pobj = proto_by_id.get(rid)
            remote_rows.append((
                rid,
                name,
                name.lower(),
                lp,
                lp.lower(),
                rem.get("class", ""),
                _compact_json(rem),
                _compact_json(pobj) if pobj is not None else None,
            ))
        conn.executemany(
            "INSERT INTO remotes(id, name, name_lower, logical_path, logical_lower, cls, remote_json, protocol_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            remote_rows,
        )

        edge_rows = []
        for idx, edge in enumerate(graph.get("edges", [])):
            edge_rows.append((
                idx,
                edge.get("kind", ""),
                edge.get("source", ""),
                edge.get("target", ""),
                _compact_json(edge),
            ))
        conn.executemany(
            "INSERT INTO edges(idx, kind, source, target, edge_json) VALUES (?, ?, ?, ?, ?)",
            edge_rows,
        )

        mc_rows = []
        for idx, mc in enumerate(graph.get("moduleCalls", [])):
            mc_rows.append((
                idx,
                str(mc.get("symbol", "")).lower(),
                mc.get("source", ""),
                mc.get("target", ""),
                _compact_json(mc),
            ))
        conn.executemany(
            "INSERT INTO module_calls(idx, symbol_lower, source, target, call_json) VALUES (?, ?, ?, ?, ?)",
            mc_rows,
        )
        conn.commit()
    finally:
        conn.close()
    return db_path
