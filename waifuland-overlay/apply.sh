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

# Keep Waifuland alive when an IPC client disconnects before reading the reply
# (otherwise the reply write raises SIGPIPE and the avatar exits with code 141).
if grep -q 'MSG_NOSIGNAL' "$SRC_DIR/LAppIPC.cpp" && grep -q 'signal(SIGPIPE, SIG_IGN)' "$SRC_DIR/LAppDelegate.cpp"; then
    echo "SIGPIPE fix already present in $SRC_DIR"
elif patch -p1 -d "$DEST" --forward --dry-run < "$HERE/sigpipe.patch" >/dev/null 2>&1; then
    patch -p1 -d "$DEST" --forward --no-backup-if-mismatch < "$HERE/sigpipe.patch" >/dev/null
    echo "Applied SIGPIPE fix to $SRC_DIR"
else
    echo "warning: could not apply SIGPIPE fix to $SRC_DIR (source differs); apply waifuland-overlay/sigpipe.patch manually" >&2
fi

# Forward mouse-wheel scroll events into the context menu so long Talk model lists scroll.
if grep -q '_contextMenu->OnScroll' "$SRC_DIR/LAppDelegate.cpp"; then
    echo "Context menu scroll fix already present in $SRC_DIR"
elif patch -p1 -d "$DEST" --forward --dry-run < "$HERE/context_menu_scroll.patch" >/dev/null 2>&1; then
    patch -p1 -d "$DEST" --forward --no-backup-if-mismatch < "$HERE/context_menu_scroll.patch" >/dev/null
    echo "Applied context menu scroll fix to $SRC_DIR"
else
    echo "warning: could not apply context menu scroll fix to $SRC_DIR (source differs); apply waifuland-overlay/context_menu_scroll.patch manually" >&2
fi
echo "Applied persona Talk model overlay to $SRC_DIR"
echo "Reconfigure before building (CMAKE_SUPPRESS_REGENERATION is on):"
echo "  cmake -S '$DEST' -B '$DEST/build'"
echo "  cmake --build '$DEST/build'"
