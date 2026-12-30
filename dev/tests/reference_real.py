"""Validate the exact CLI against a supplied export, without running imported code."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.parse import unquote

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


def fingerprint(root, skip_ref=False):
    result = {}
    for parent, directories, files in os.walk(root):
        if skip_ref and Path(parent) == root:
            directories[:] = [name for name in directories if name != "_ref"]
        for name in files:
            path = Path(parent) / name
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--watch", type=Path)
    parser.add_argument("--expect-grapple", action="store_true")
    args = parser.parse_args()
    directory = args.export.resolve()
    source = ROOT / "scripts/potassium_ref.py"
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    before = fingerprint(directory, skip_ref=True)
    timings = []
    results = []
    first = None
    manifest = json.loads((directory / "studio-import-manifest.json").read_text(encoding="utf-8-sig"))
    # With a place ID the first run establishes the automatic comparison baseline.
    # Compare two runs with identical baseline inputs, still checking originals on every run.
    place = manifest.get("placeId")
    warmup = int(type(place) is int and place > 0)
    for iteration in range(2 + warmup):
        command = [sys.executable, "-B", str(source), str(directory)]
        if args.watch:
            command += ["--watch", str(args.watch.resolve())]
        start = time.perf_counter()
        result = subprocess.run(command, capture_output=True, encoding="utf-8", timeout=180)
        timings.append(round(time.perf_counter() - start, 4))
        results.append({"exitCode": result.returncode, "stdout": result.stdout, "stderr": result.stderr})
        assert result.returncode == 0, result.stderr
        generated = fingerprint(directory / "_ref")
        assert before == fingerprint(directory, skip_ref=True), "An original file changed"
        if iteration < warmup:
            continue
        if iteration == warmup:
            first = generated
        else:
            assert first == generated, "Two identical invocations produced different bytes"
    ref = directory / "_ref"
    graph = json.loads((ref / "graph.json").read_text(encoding="utf-8"))
    expected = [node for node in manifest["nodes"] if node.get("rojoFile") is not None]
    nodes = {node["id"]: node for node in graph["nodes"]}
    copied = [node for node in graph["nodes"] if node["readableFile"] is not None]
    assert len(copied) == len(expected)
    clones = graph["dedup"]["canonicalMap"]
    owners = [node for node in copied if node["id"] not in clones]
    paths = {node["readableFile"] for node in owners}
    assert len({path.casefold() for path in paths}) == len(owners)
    assert paths == {p.relative_to(ref).as_posix() for p in (ref / "readable").rglob("*.luau")}
    for copy_id, owner in clones.items():
        assert owner not in clones and nodes[copy_id]["runtimeCloneOf"] == owner
        assert nodes[copy_id]["readableFile"] == nodes[owner]["readableFile"]
    for node in expected:
        readable = nodes[node["id"]]["readableFile"]
        original = (directory / node["rojoFile"].replace("\\", "/")).read_bytes()
        data = (ref / readable).read_bytes()
        bom = b"\xef\xbb\xbf"
        text = data[3:] if data.startswith(bom) else data
        lines = text.split(b"\n", graph["headerLines"])
        assert len(lines) == graph["headerLines"] + 1
        assert all(line.startswith(b"-- ") for line in lines[:-1])
        reconstructed = (bom if original.startswith(bom) else b"") + lines[-1]
        assert reconstructed == original, f"Changed original body in {readable}"
        details = next(line.decode("utf-8")[12:] for line in lines if line.startswith(b"-- DETAILS: "))
        target, anchor = details.split("#", 1)
        detail_path = ((ref / readable).parent / target).resolve()
        assert detail_path.is_relative_to(ref)
        assert f'<a id="{anchor}"></a>' in detail_path.read_text(encoding="utf-8")
    document_sizes = {name: (ref / name).stat().st_size for name in ("INDEX.md", "REMOTES.md", "CHANGES.md")}
    assert all(size < 10_000 for size in document_sizes.values())
    links = 0
    for path in ref.rglob("*.md"):
        text = path.read_text(encoding="utf-8")
        for target in re.findall(r"\]\(([^\n)]+)\)", text):
            target = unquote(target.split("#", 1)[0])
            destination = (path.parent / target).resolve()
            assert destination.is_relative_to(ref), (path.name, target)
            assert destination.is_file(), (path.name, target)
            links += 1
    report = {"toolSha256": source_sha, "export": str(directory), "originalFiles": len(before),
              "sourceFileCount": len(copied), "originalFilesUnchanged": True, "bodyBytesPreserved": True,
              "deterministic": True, "summaryBytes": document_sizes, "localLinksVerified": links,
              "warmupRuns": warmup, "wallSeconds": timings, "stats": graph["stats"], "runs": results}
    if args.expect_grapple:
        grapple = next(node for node in graph["nodes"] if node["pathSegments"] == ["ReplicatedStorage", "Movement", "Specials", "Grapple"] and node["className"] == "ModuleScript")
        analysis = graph["scripts"][grapple["id"]]
        # Independently reviewed against original Grapple source, not parser-generated expectations.
        expected_api = {"new", "Cast", "Initialise", "UpdateAbilities", "OnClientEvent", "UpgradeChanged", "SharkTail", "Reset", "OnGiftCollected", "OnRootAnchored", "End", "Start", "SpecialAction", "AltSpecialAction", "RefreshStaminaUI", "OnStateChanged", "Step"}
        assert {item["name"] for item in analysis["exports"]} == expected_api
        target = next(node for node in graph["nodes"] if node["pathSegments"] == ["ReplicatedStorage", "Movement", "Events", "GrappleReplicator"])
        assert target["className"] == "RemoteEvent"
        uses = [edge for edge in analysis["remotes"] if edge["target"] == target["id"]]
        assert {(edge["line"], edge["api"]) for edge in uses} == {(156, "OnClientEvent:Connect"), (323, "FireServer"), (435, "FireServer"), (510, "FireServer")}
        assert any(nodes[edge["target"]]["pathSegments"] == ["ReplicatedStorage", "Mobile", "MobileHandler"] for edge in analysis["requires"])
        report["grapple"] = {"readableFile": grapple["readableFile"], "exports": sorted(expected_api),
                             "remote": target["logicalPath"], "sendSites": 3, "listenSites": 1, "passed": True}
    assert source_sha == hashlib.sha256(source.read_bytes()).hexdigest(), "Tool changed during validation"
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key not in {"runs", "grapple"}}, ensure_ascii=True))


if __name__ == "__main__":
    main()
