#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
DEST="${1:-}"
if [[ -z $DEST ]]; then
    echo "usage: apply.sh /path/to/waifuland" >&2
    exit 2
fi
SRC_DIR="$DEST/src"
if [[ ! -d $SRC_DIR ]]; then
    echo "error: $SRC_DIR not found" >&2
    exit 1
fi
install -Dm644 "$HERE/LAppT3Chan.hpp" "$SRC_DIR/LAppT3Chan.hpp"
install -Dm644 "$HERE/LAppT3Chan.cpp" "$SRC_DIR/LAppT3Chan.cpp"
install -Dm644 "$HERE/LAppContextMenu.hpp" "$SRC_DIR/LAppContextMenu.hpp"
install -Dm644 "$HERE/LAppContextMenu.cpp" "$SRC_DIR/LAppContextMenu.cpp"
install -Dm644 "$HERE/CMakeLists.txt" "$SRC_DIR/CMakeLists.txt"
echo "Applied persona Talk model overlay to $SRC_DIR"
echo "Reconfigure before building (CMAKE_SUPPRESS_REGENERATION is on):"
echo "  cmake -S '$DEST' -B '$DEST/build'"
echo "  cmake --build '$DEST/build'"
