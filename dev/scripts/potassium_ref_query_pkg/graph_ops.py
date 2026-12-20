"""Precision multi-layer graph engine for token-minimal AI Agent querying and exact Mermaid drawing.

Provides 3 zero-hallucination, O(V+E) graph operations over `_ref/graph.json`:
1. `render_subgraph`: focused N-hop neighborhood around ANY Script, Remote, Attribute, Tag, or Cluster,
   in `compact` (ultra-low-token 1-line arrows), `mermaid` (syntax-verified diagram), or `json` format.
2. `find_shortest_path`: exact BFS shortest causal/dependency path between ANY two entities across
   `require`, `call`, `remote_send`/`remote_listen`, and `state_bus` (Attribute/Tag) edges.
3. `analyze_impact`: exact upstream/downstream blast radius layered by hop distance + compact Mermaid.
"""
from __future__ import annotations
from collections import defaultdict, deque
import re

_UNSAFE_MERMAID_RE = re.compile(r'["`<>\\\[\]\(\)\{\}\r\n]+')


def safe_mermaid_label(text: str, limit: int = 40) -> str:
    cleaned = _UNSAFE_MERMAID_RE.sub(" ", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > limit:
        cleaned = cleaned[: max(4, limit - 3)].rstrip() + "..."
    return cleaned or "unnamed"


def _short_path(logical: str) -> str:
    parts = [p for p in logical.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return parts[0] if parts else logical


class TypedGraph:
    """In-memory deduplicated multi-layer directed graph backed strictly by `graph.json`."""

    def __init__(self, graph: dict):
        self.graph = graph
        self.clone_map = (graph.get("dedup") or {}).get("canonicalMap") or {}
        # Shared bytes do not imply shared dependencies. Keep analyzed instances
        # separate and only alias clones without their own analysis record.
        analyzed = graph.get("scripts") or {}
        self.clone_set = self.clone_map.keys() - analyzed.keys()
        self.nodes_raw = {n["id"]: n for n in graph.get("nodes", [])}
        self.health_map = (graph.get("decompileHealth") or {}).get("perScript") or {}

        # Unified node table: key -> {id, kind, label, fullPath, className, isLibrary}
        # Keys: script/remote node IDs as-is; attributes as `attr:<key>`; tags as `tag:<key>`.
        self.vnodes: dict[str, dict] = {}
        self.out_edges: dict[str, list[dict]] = defaultdict(list)
        self.in_edges: dict[str, list[dict]] = defaultdict(list)

        self._build()
        # Preserve exact paths, including stale aliases, before fuzzy matching.
        paths = defaultdict(set)
        for nid, node in self.vnodes.items():
            paths[node["fullPath"].lower()].add(nid)
        for copy in self.clone_set:
            owner = self.clone_map[copy]
            path = self.nodes_raw.get(copy, {}).get("logicalPath")
            if path:
                paths[path.lower()].add(owner)
        self.exact_paths = {
            path: sorted((nid for nid in ids if nid in self.vnodes),
                         key=lambda nid: (self.vnodes[nid]["fullPath"].lower() != path, nid))
            for path, ids in paths.items()
        }

    def _is_library(self, node_id: str) -> bool:
        h = self.health_map.get(node_id)
        if h is not None:
            return bool(h.get("isLibrary"))
        lp = (self.nodes_raw.get(node_id) or {}).get("logicalPath", "")
        return "/Packages/" in f"/{lp}/" or "/_Index/" in f"/{lp}/"

    def _ensure_node(self, key: str, kind: str, full_path: str, cls_name: str = "") -> None:
        if key not in self.vnodes:
            self.vnodes[key] = {
                "id": key,
                "kind": kind,
                "label": _short_path(full_path) if kind in {"script", "remote"} else full_path,
                "fullPath": full_path,
                "className": cls_name,
                "isLibrary": self._is_library(key) if kind == "script" else False,
            }

    def _add_edge(self, src: str, dst: str, kind: str, label: str, line: int | None = None) -> None:
        if src == dst:
            return
        rec = {"from": src, "to": dst, "kind": kind, "label": label}
        if line is not None:
            rec["line"] = line
        self.out_edges[src].append(rec)
        self.in_edges[dst].append(rec)

    def _build(self) -> None:
        # 1. Register script instances and remote nodes
        for nid, n in self.nodes_raw.items():
            if nid in self.clone_set:
                continue
            cls = n.get("className", "")
            if cls in {"ModuleScript", "Script", "LocalScript"}:
                self._ensure_node(nid, "script", n.get("logicalPath", nid), cls)
            elif cls in {"RemoteEvent", "RemoteFunction", "UnreliableRemoteEvent", "BindableEvent", "BindableFunction"}:
                self._ensure_node(nid, "remote", n.get("logicalPath", nid), cls)

        # Collect called symbols per (source, target) to enrich require edges cleanly
        call_syms: dict[tuple[str, str], set[str]] = defaultdict(set)
        for mc in self.graph.get("moduleCalls", []):
            s, t = mc.get("source"), mc.get("target")
            if s in self.clone_set or t in self.clone_set:
                continue
            if s in self.vnodes and t in self.vnodes and mc.get("symbol"):
                call_syms[(s, t)].add(str(mc["symbol"]))

        # 2. Add require & remote edges (deduplicated per (src, dst, kind, label))
        seen = set()
        for e in self.graph.get("edges", []):
            s, t = e.get("source"), e.get("target")
            if s in self.clone_set or t in self.clone_set:
                continue
            if s not in self.vnodes or t not in self.vnodes:
                continue
            ekind = e.get("kind")
            line = e.get("line")
            if ekind == "require":
                syms = sorted(call_syms.get((s, t), ()))
                lbl = f"require [{', '.join(syms[:3])}]" if syms else "require"
                sig = (s, t, "require", lbl)
                if sig not in seen:
                    seen.add(sig)
                    self._add_edge(s, t, "require", lbl, line)
            elif ekind == "remote":
                mode = e.get("mode", "")
                api = str(e.get("api", "remote")).split(":")[0]
                if mode == "send":
                    sig = (s, t, "remote_send", api)
                    if sig not in seen:
                        seen.add(sig)
                        self._add_edge(s, t, "remote_send", api, line)
                elif mode in {"listen", "handler"}:
                    sig = (t, s, "remote_listen", api)
                    if sig not in seen:
                        seen.add(sig)
                        self._add_edge(t, s, "remote_listen", api, line)

        # Protocol commands aggregate multiple call sites and cannot label an individual edge.
        # 3. Add State Bus edges (Attributes & CollectionService Tags)
        # The analyzer records literal state operations once per shared source.
        # Relative require targets above remain local to each instance.
        copies = defaultdict(list)
        for copy, owner in sorted(self.clone_map.items()):
            if copy in self.vnodes and owner in self.vnodes:
                copies[owner].append(copy)
        sbus = self.graph.get("stateBus") or {}
        for bucket, prefix, kind_name in (("attributes", "attr:", "attribute"), ("tags", "tag:", "tag")):
            for item in sbus.get(bucket) or []:
                bkey = prefix + item["key"]
                self._ensure_node(bkey, kind_name, f"{kind_name.capitalize()}: {item['key']}", kind_name)
                for bucket_name, role in (("writers", "write"), ("listeners", "listen"), ("readers", "read")):
                    kind = "state_" + role
                    for site in item.get(bucket_name, []):
                        owner = site.get("script")
                        if owner not in self.vnodes or (owner, bkey, kind) in seen:
                            continue
                        seen.add((owner, bkey, kind))
                        for sid in (owner, *copies.get(owner, ())):
                            src, dst = (sid, bkey) if role == "write" else (bkey, sid)
                            self._add_edge(src, dst, kind, site.get("api", role), site.get("line"))

    def resolve_seeds(self, query: str, limit: int = 5) -> list[str]:
        """Find best-matching graph node IDs for any Script, Remote, Attribute, or Tag query."""
        q = query.strip().lower()
        if not q:
            return []
        key = query.strip()
        if key in self.vnodes:
            return [key]
        if key in self.clone_map:
            owner = self.clone_map[key]
            return [owner] if owner in self.vnodes else []
        if q in self.exact_paths:
            return self.exact_paths[q][:limit]
        scored = []
        for nid, info in self.vnodes.items():
            if nid in self.clone_map:
                continue  # Keep fuzzy searches focused on templates.
            fp = info["fullPath"].lower()
            lbl = info["label"].lower()
            leaf = fp.split("/")[-1]
            if q == fp or q == leaf or q == lbl or q == nid.lower():
                score = 0
            elif leaf.startswith(q) or lbl.startswith(q):
                score = 1
            elif q in leaf:
                score = 2
            elif q in fp:
                score = 3
            else:
                continue
            deg = len(self.out_edges.get(nid, [])) + len(self.in_edges.get(nid, []))
            scored.append((score, 1 if info["isLibrary"] else 0, -deg, fp, nid))
        scored.sort()
        return [item[4] for item in scored[:limit]]

    def _ambiguous_path(self, query: str, seeds: list[str]) -> dict | None:
        if len(seeds) > 1 and query.strip().lower() in self.exact_paths:
            candidates = self.exact_paths[query.strip().lower()]
            return {"query": query, "found": False, "error": "Ambiguous path. Query by node ID.",
                    "candidateIds": candidates[:30], "candidateCount": len(candidates)}
        return None

    def format_mermaid(self, node_ids: list[str], edges: list[dict], direction: str = "LR") -> str:
        """Render a syntax-verified Mermaid flowchart with distinct shapes per semantic type."""
        id_map = {nid: f"N{idx}" for idx, nid in enumerate(node_ids)}
        lines = [f"flowchart {direction}"]
        for nid in node_ids:
            info = self.vnodes[nid]
            mid = id_map[nid]
            lbl = safe_mermaid_label(info["label"], 36)
            kind = info["kind"]
            if kind == "remote":
                lines.append(f'    {mid}{{{{"{lbl}"}}}}')
            elif kind in {"attribute", "tag"}:
                lines.append(f'    {mid}(["{lbl}"])')
            else:
                lines.append(f'    {mid}["{lbl}"]')
        for e in edges:
            if e["from"] in id_map and e["to"] in id_map:
                elbl = safe_mermaid_label(e["label"], 26)
                arrow = "-->" if e["kind"] in {"require", "remote_send", "state_write"} else "-.->"
                lines.append(f"    {id_map[e['from']]} {arrow}|{elbl}| {id_map[e['to']]}")
        return "\n".join(lines)

    @staticmethod
    def _script_endpoint(edge: dict) -> str:
        # Listener and reader edges point into the script that owns the source line.
        return edge["to"] if edge["kind"] in {"remote_listen", "state_read", "state_listen"} else edge["from"]

    def format_compact_edges(self, edges: list[dict]) -> list[str]:
        """Ultra-low-token 1-line-per-edge notation for AI agents."""
        out = []
        for e in edges:
            src = self.vnodes[e["from"]]["label"]
            dst = self.vnodes[e["to"]]["label"]
            ln = f":{e['line']}" if e.get("line") else ""
            if self._script_endpoint(e) == e["to"]:
                dst += ln
            else:
                src += ln
            out.append(f"{src} --[{e['label']}]--> {dst}")
        return out

    def render_subgraph(
        self,
        query: str,
        depth: int = 2,
        fmt: str = "compact",
        max_nodes: int = 24,
        include_libraries: bool = False,
    ) -> dict:
        seeds = self.resolve_seeds(query, limit=3)
        if not seeds:
            return {"query": query, "found": False, "error": "No matching script, remote, attribute, or tag found"}
        if error := self._ambiguous_path(query, seeds):
            return error
        root = seeds[0]
        max_depth = max(1, min(int(depth), 4))
        cap = max(4, min(int(max_nodes), 60))

        visited = [root]
        visited_set = {root}
        q = deque([(root, 0)])
        collected_edges = []
        seen_edges = set()

        while q and len(visited) < cap:
            cur, d = q.popleft()
            if d >= max_depth:
                continue
            neighbors = list(self.out_edges.get(cur, [])) + list(self.in_edges.get(cur, []))
            # Prioritize gameplay & remote/state edges before library nodes
            neighbors.sort(key=lambda e: (
                1 if (self.vnodes[e["to"]]["isLibrary"] or self.vnodes[e["from"]]["isLibrary"]) else 0,
                0 if e["kind"] in {"remote_send", "remote_listen", "state_write", "state_listen"} else 1,
                e["from"],
                e["to"],
            ))
            for e in neighbors:
                other = e["to"] if e["from"] == cur else e["from"]
                if not include_libraries and other != root and self.vnodes[other]["isLibrary"]:
                    continue
                if other not in visited_set:
                    if len(visited) >= cap:
                        continue
                    visited_set.add(other)
                    visited.append(other)
                    q.append((other, d + 1))
                ek = (e["from"], e["to"], e["kind"], e["label"])
                if ek not in seen_edges and e["from"] in visited_set and e["to"] in visited_set:
                    seen_edges.add(ek)
                    collected_edges.append(e)

        # Also add cross-edges already connecting nodes inside `visited_set`
        for nid in visited:
            for e in self.out_edges.get(nid, []):
                if e["to"] in visited_set:
                    ek = (e["from"], e["to"], e["kind"], e["label"])
                    if ek not in seen_edges and len(collected_edges) < cap * 3:
                        seen_edges.add(ek)
                        collected_edges.append(e)

        mode = (fmt or "compact").strip().lower()
        res = {
            "found": True,
            "root": self.vnodes[root]["fullPath"],
            "rootKind": self.vnodes[root]["kind"],
            "depth": max_depth,
            "nodeCount": len(visited),
            "edgeCount": len(collected_edges),
            "truncated": len(visited) >= cap,
            "otherMatches": [self.vnodes[s]["fullPath"] for s in seeds[1:]],
        }
        if mode == "mermaid":
            res["mermaid"] = self.format_mermaid(visited, collected_edges)
        elif mode == "json":
            res["nodes"] = [self.vnodes[n] for n in visited]
            res["edges"] = collected_edges
        else:
            res["compactEdges"] = self.format_compact_edges(collected_edges)
            res["mermaid"] = self.format_mermaid(visited, collected_edges)
        return res

    def find_shortest_path(self, src_query: str, dst_query: str, max_hops: int = 6, undirected: bool = False) -> dict:
        src_seeds = self.resolve_seeds(src_query, limit=3)
        dst_seeds = self.resolve_seeds(dst_query, limit=3)
        if not src_seeds:
            return {"found": False, "error": f"Source not found: {src_query}"}
        if not dst_seeds:
            return {"found": False, "error": f"Destination not found: {dst_query}"}

        for query, seeds in ((src_query, src_seeds), (dst_query, dst_seeds)):
            if error := self._ambiguous_path(query, seeds):
                return error
        src, dst = src_seeds[0], dst_seeds[0]
        limit_hops = max(1, min(int(max_hops), 10))
        if src == dst:
            return {
                "found": True,
                "hops": 0,
                "source": self.vnodes[src]["fullPath"],
                "target": self.vnodes[dst]["fullPath"],
                "steps": [],
                "evidence": [],
                "usedUndirectedFallback": False,
                "mermaid": self.format_mermaid([src], []),
            }

        def bfs(allow_reverse: bool):
            queue = deque([(src, [])])
            seen = {src}
            while queue:
                cur, path = queue.popleft()
                if len(path) >= limit_hops:
                    continue
                candidates = [(e["to"], e) for e in self.out_edges.get(cur, [])]
                if allow_reverse:
                    candidates += [(e["from"], e) for e in self.in_edges.get(cur, [])]
                for nxt, edge in candidates:
                    if nxt in seen:
                        continue
                    new_path = path + [edge]
                    if nxt == dst:
                        return new_path
                    seen.add(nxt)
                    queue.append((nxt, new_path))
            return None

        found_path = bfs(allow_reverse=undirected)
        used_undirected = undirected
        if found_path is None and not undirected:
            found_path = bfs(allow_reverse=True)
            used_undirected = found_path is not None

        if found_path is None:
            return {
                "found": False,
                "source": self.vnodes[src]["fullPath"],
                "target": self.vnodes[dst]["fullPath"],
                "maxHops": limit_hops,
                "error": f"No path within {limit_hops} hops",
            }

        path_nodes = [src]
        evidence = []
        for edge in found_path:
            current = path_nodes[-1]
            reverse = edge["to"] == current
            nxt = edge["from"] if reverse else edge["to"]
            evidence.append({
                "walkFrom": current, "walkTo": nxt, "reversed": reverse, "kind": edge["kind"],
                "scriptId": self._script_endpoint(edge), "line": edge.get("line"),
            })
            sid = evidence[-1]["scriptId"]
            if edge["kind"].startswith("state_") and sid in self.clone_map:
                evidence[-1]["sharedSourceId"] = self.clone_map[sid]
            path_nodes.append(nxt)

        return {
            "found": True,
            "hops": len(found_path),
            "directed": not used_undirected,
            "source": self.vnodes[src]["fullPath"],
            "target": self.vnodes[dst]["fullPath"],
            "steps": self.format_compact_edges(found_path),
            "evidence": evidence,
            "usedUndirectedFallback": used_undirected and not undirected,
            "mermaid": self.format_mermaid(path_nodes, found_path),
        }

    def analyze_impact(
        self,
        query: str,
        depth: int = 3,
        direction: str = "both",
        include_libraries: bool = False,
    ) -> dict:
        seeds = self.resolve_seeds(query, limit=3)
        if not seeds:
            return {"query": query, "found": False, "error": "No matching script, remote, attribute, or tag found"}
        if error := self._ambiguous_path(query, seeds):
            return error
        root = seeds[0]
        max_depth = max(1, min(int(depth), 5))
        dir_mode = (direction or "both").strip().lower()

        def walk(forward: bool):
            layers: dict[int, list[dict]] = defaultdict(list)
            edges_out = []
            seen = {root}
            q = deque([(root, 0)])
            while q:
                cur, d = q.popleft()
                if d >= max_depth:
                    continue
                elist = self.out_edges.get(cur, []) if forward else self.in_edges.get(cur, [])
                for e in elist:
                    nxt = e["to"] if forward else e["from"]
                    if not include_libraries and self.vnodes[nxt]["isLibrary"]:
                        continue
                    edges_out.append(e)
                    if nxt not in seen:
                        seen.add(nxt)
                        layers[d + 1].append({
                            "path": self.vnodes[nxt]["fullPath"],
                            "kind": self.vnodes[nxt]["kind"],
                            "via": e["label"],
                        })
                        q.append((nxt, d + 1))
            return {f"hop{k}": v[:25] for k, v in sorted(layers.items())}, edges_out, seen

        upstream_layers, up_edges, up_nodes = ({}, [], {root})
        downstream_layers, down_edges, down_nodes = ({}, [], {root})
        if dir_mode in {"both", "upstream", "callers", "in"}:
            upstream_layers, up_edges, up_nodes = walk(forward=False)
        if dir_mode in {"both", "downstream", "deps", "out"}:
            downstream_layers, down_edges, down_nodes = walk(forward=True)

        # Build compact Mermaid capped at 24 nodes for instant visual inspection
        all_nodes = [root] + [n for n in sorted(up_nodes | down_nodes) if n != root]
        all_nodes = all_nodes[:24]
        nset = set(all_nodes)
        all_edges = []
        seen_e = set()
        for e in up_edges + down_edges:
            if e["from"] in nset and e["to"] in nset:
                ek = (e["from"], e["to"], e["kind"], e["label"])
                if ek not in seen_e:
                    seen_e.add(ek)
                    all_edges.append(e)

        return {
            "found": True,
            "target": self.vnodes[root]["fullPath"],
            "targetKind": self.vnodes[root]["kind"],
            "direction": dir_mode,
            "depth": max_depth,
            "upstreamCount": len(up_nodes) - 1,
            "downstreamCount": len(down_nodes) - 1,
            "upstream": upstream_layers,
            "downstream": downstream_layers,
            "mermaid": self.format_mermaid(all_nodes, all_edges[:40]),
        }
