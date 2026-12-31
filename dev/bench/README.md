# dev/bench: compare open-source Luau decompilers

A standalone harness that runs open-source Luau decompilers on the same
bytecode and scores them. It does not touch the exporter.

Only license-clean tools are built by `ci/build_tool.sh` (MIT and Apache-2.0).
Sunberry (GPL-3.0) is listed in `decompilers.json` as an optional separate
external CLI program (never linked, vendored or shipped). Unlicensed tools and
AGPL tools are excluded.

## Files

| file | what it does |
|---|---|
| `decompiler_bench.py` | the harness: `corpus` mode (ground truth) and `dump` mode (real dumps, counts only) |
| `luau_container.py` | unpacks raw / Zstd / RSB1 containers and undoes the Roblox opcode encoding |
| `prepare_conformance.py` | turns Luau's own conformance tests into deterministic corpus files |
| `decompilers.json` | how to call each decompiler (binary path under `--bin`, arguments, output kind) |
| `corpus/` | hand-written Luau programs that each print a deterministic result |
| `ci/build_tool.sh` | builds one permissive decompiler or Luau CLI from a pinned commit |
| `HUONG-DAN.md` | short Vietnamese steps for running dump mode on a Windows PC |

## Scores (corpus mode)

Each source is compiled with `luau-compile --binary -O{0,1,2} -g1`, decompiled,
then checked:

- **output**: the decompiler wrote non-empty source.
- **compiles again**: `luau-compile --null` accepts the output.
- **same behaviour**: running the output with `luau` gives the same exit code and stdout as the original.
  Conformance files count their `assert` calls, so an empty program cannot pass.
- **bytecode match**: overlap of opcode counts between the original bytecode and the recompiled output.
- **failure marker**, **crash**, **timeout**, time per file.

A second track (`--luau-compile-old`, label `v6`) uses an older compiler so tools
that only read old bytecode versions still get a score.

## Running

```
python -I dev/bench/decompiler_bench.py corpus --bin BIN --luau BIN/luau/luau \
    --luau-compile BIN/luau/luau-compile --corpus dev/bench/corpus --md out.md
python -I dev/bench/decompiler_bench.py dump --bin BIN \
    --luau-compile BIN/luau/luau-compile DUMP_FOLDER --md out.md
```

`BIN` holds one folder per decompiler, as in `decompilers.json`. A decompiler
whose binary is missing is skipped. The CI workflows `roundtrip-ensemble.yml`,
`rosetta.yml`, `polish-roundtrip.yml` and `type-precision.yml` use this folder
directly.

Downloaded decompilers are third-party code. Run them on bytecode you are allowed
to process, and prefer a throwaway machine or the CI runner.
