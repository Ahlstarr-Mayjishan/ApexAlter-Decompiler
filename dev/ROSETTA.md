# Offline round-trip benchmarks

This measures the Python ApexAlter ensemble in `scripts/luau_roundtrip.py`, not the
Windows exporter or Rust polish pass. Sunberry is an independent GPL executable,
never linked or shipped. Sunberry runs first in strict mode. If its nonempty source recompiles at O1,
the adapter usually returns it without scoring or splicing. It keeps all
candidates for the existing picker when the input contains informative types
and named captures, or when fewer than 90% of at least ten method calls
survive recompilation within the same bytecode version. Method counts alone
are unreliable across bytecode generations.
On refusal or invalid source it falls back to Tovek and Fission. A structural match alone does
not establish equivalent behavior.

From the repository root put luau, luau-compile, sunberry, luau-lifter,
Fission.Batch (with its worker) and rosetta on PATH. See the workflow for
source revisions and the additional 590 and 663 compilers. Use a path without
spaces in Rosetta command templates.

```sh
python -IB dev/tests/rosetta_adapter.py
python -IB dev/scripts/rosetta_adapter.py regress
rosetta bench --quick --tier correct --decompiler "apex=python -IB dev/scripts/rosetta_adapter.py apex {}"
rosetta fidelity ./private-corpus --decompiler "apex=python -IB dev/scripts/rosetta_adapter.py apex {} --roblox"
```

Use apex, sunberry, tovek or fission before the input filename. Stdout is
source only. Exit 3 indicates refusal. For Roblox-encoded dumps the adapter
unpacks any Zstd/RSB1 container and undoes the opcode multiplier before calling
Fission.Batch, so all three engines participate. Keep dumps offline. Fidelity measures structure
without running scripts. Never use external dumps as executable fixtures.

Add one trusted deterministic program per `tests/regress.d/NNN-name.luau`.
Start with a unique `--== name` line and print the observable result. Record
the seed in a comment for minimized fuzz failures. Cases run separately in
filename order at O1 and O2. Each decompilation repeats twice and the selected
source must be stable and print the original output.

Both quick and full Rosetta-8 correct runs require nasty1321 to pass at
O1g2+k663, even if gains elsewhere offset a failure. Full runs also require
nasty1313 at O2g1+k590. The quick sample skips that combination.
PRs compare quick public pass counts on identical suites. On first adoption
the base uses the new driver with the base revision's picker. This is a
starting baseline, not a comparison to a previously shipped CLI. Scheduled
and manual runs produce all four public tiers. Inspect per-engine JSON,
including seconds, failures and refusals. These scores exclude private tests.
