#!/usr/bin/env bash
# Build one license-clean decompiler (or the Luau CLI) from a pinned commit into OUT/<name>/.
#
# Usage: build_tool.sh NAME WORK_DIR OUT_DIR [COMMIT]
# COMMIT replaces the pinned one (the weekly check in tool-pins.yml builds newer ones).
#
# Used by the benchmark workflows on ubuntu and windows runners (Git Bash on
# Windows). The workflow step sets up the toolchain first (rustup / dotnet /
# MSVC environment); this script only clones and builds permissive (MIT /
# Apache-2.0) tools, plus Sunberry (GPL-3.0) as a separate program that is never
# linked or shipped. No unlicensed (Astra) or AGPL tools are included.
set -euo pipefail

name="$1"
work="$(mkdir -p "$2" && cd "$2" && pwd)"
out="$(mkdir -p "$3" && cd "$3" && pwd)"

exe=""
rid="linux-x64"
if [[ "${RUNNER_OS:-$(uname -s)}" == Windows* || "$(uname -s)" == MINGW* || "$(uname -s)" == MSYS* ]]; then
  exe=".exe"
  rid="win-x64"
fi
jobs="$(nproc 2>/dev/null || echo 2)"

# name -> "repo sha"
declare -A SRC=(
  [luau]="luau-lang/luau d87dca357ec377579c12e68651356f7d08fbedfb"          # 0.750, bytecode v14
  [luau-old]="luau-lang/luau 3e1c94ec2c1a077497b7ac21f580745c7aeeefae"      # 0.700, bytecode v6
  [medal]="shrimp-nz/medal 92a4e03bef0d3c2bb0511bdba6c5f95b1df96003"
  [pumbaa]="PumbaaDev/luau-decompiler ee07098c31e11601a9ca434bc12932a4ded65f7b"
  [jte]="jte/lua-decompiler feef0240126d8b0e34db0dff4c63608ccb2aa265"
  [unluac]="x3zvawq/unluac-rs 405381eca435406d4822422655d4a4bd5c22e574"
  [unluau]="bananasov/unluau 1a232b9805875eeb24380427179fcc2a3570be94"
  [deluau]="DanielBenGD/Deluau c368e134267af86367741866c2fe868c129df161"
)

# The tools of the ensemble are pinned in tool_pins.txt.
while read -r tool repo sha; do
  [[ "$tool" == \#* || -z "$tool" ]] || SRC[$tool]="$repo ${sha%$'\r'}"
done < "$(dirname "${BASH_SOURCE[0]}")/tool_pins.txt"

read -r repo sha <<<"${SRC[$name]:?unknown tool $name}"
sha="${4:-$sha}"
src="$work/$name"
rm -rf "$src"
git init -q "$src"
git -C "$src" remote add origin "https://github.com/$repo.git"
git -C "$src" fetch -q --depth 1 origin "$sha"
git -C "$src" checkout -q FETCH_HEAD
cd "$src"
dest="$out/$name"
mkdir -p "$dest"

# Copy the first file that exists to $dest/$2.
take() {
  local target="$1"; shift
  for f in "$@"; do
    if [[ -f "$f" ]]; then cp "$f" "$dest/$target"; return 0; fi
  done
  echo "build_tool: none of these were built: $*" >&2
  return 1
}

cargo_build() {  # toolchain, then cargo args
  local tc="$1"; shift
  cargo "+$tc" build --release "$@"
}

case "$name" in
  luau|luau-old)
    cmake -S . -B build -DCMAKE_BUILD_TYPE=Release -DLUAU_BUILD_TESTS=OFF
    cmake --build build --config Release --target Luau.Repl.CLI Luau.Compile.CLI --parallel "$jobs"
    take "luau$exe" "build/Release/luau$exe" "build/luau$exe"
    take "luau-compile$exe" "build/Release/luau-compile$exe" "build/luau-compile$exe"
    ;;
  fission)
    # Same configure line as Fission's own release workflow (clang + Ninja).
    cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
      -DBUILD_TESTING=OFF -DBUILD_FUZZING=OFF -DUSE_CCACHE=OFF
    cmake --build build --target Fission.Batch Fission.Batch.Worker --parallel "$jobs"
    take "Fission.Batch$exe" "build/Fission.Batch$exe"
    cp build/Fission.Batch.Worker"$exe" "$dest/" 2>/dev/null || true
    ;;
  tovek)
    cargo_build nightly-2026-06-15 --locked -p luau-lifter
    take "luau-lifter$exe" "target/release/luau-lifter$exe"
    ;;
  sunberry)
    # Its rust-toolchain file picks the compiler.
    CARGO_PROFILE_RELEASE_DEBUG=0 CARGO_PROFILE_RELEASE_LTO=false cargo build --release -p sunberry
    take "sunberry$exe" "target/release/sunberry$exe"
    ;;
  medal)
    # Archived, no Cargo.lock. It needs `let_chains` on edition 2021 (gone from late-2025
    # nightlies) and current crates need edition 2024 (from early-2025 nightlies),
    # so use an early-2025 nightly and let cargo pick crate versions that suit it.
    CARGO_RESOLVER_INCOMPATIBLE_RUST_VERSIONS=fallback cargo_build nightly-2025-03-01 -p luau-lifter
    take "luau-lifter$exe" "target/release/luau-lifter$exe"
    ;;
  pumbaa)
    cargo_build stable --locked -p luau-cli
    take "luau-decompiler$exe" "target/release/luau-decompiler$exe"
    ;;
  jte)
    cargo_build stable --locked -p cli
    take "cli$exe" "target/release/cli$exe"
    ;;
  unluac)
    cargo_build stable --locked -p unluac-cli
    take "unluac-cli$exe" "target/release/unluac-cli$exe"
    ;;
  unluau|deluau)
    dotnet publish src/Unluau.CLI/Unluau.CLI.csproj -c Release -r "$rid" \
      -p:SelfContained=true -p:PublishSingleFile=true \
      -p:IncludeNativeLibrariesForSelfExtract=true -o "$work/$name-publish"
    take "Unluau.CLI$exe" "$work/$name-publish/Unluau.CLI$exe"
    ;;
  *)
    echo "unknown tool $name" >&2; exit 2 ;;
esac

echo "$repo $sha" > "$dest/SOURCE.txt"
ls -la "$dest"
