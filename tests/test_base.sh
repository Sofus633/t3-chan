#!/usr/bin/env bash
# Automated test suite for t3-chan base release.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/.." && pwd)"
PASS=0
FAIL=0

ok()   { printf '[PASS] %s\n' "$*"; PASS=$((PASS + 1)); }
fail() { printf '[FAIL] %s\n' "$*" >&2; FAIL=$((FAIL + 1)); }

echo "=== t3-chan Base Test Suite ==="

# 1. Shell syntax checks
for sh_file in "$REPO_DIR/bin/t3-chan" "$REPO_DIR/install.sh" "$REPO_DIR/doctor.sh" "$REPO_DIR/tests/test_base.sh"; do
    if bash -n "$sh_file"; then
        ok "bash -n $(basename "$sh_file")"
    else
        fail "bash -n $(basename "$sh_file")"
    fi
done

# 2. Python syntax checks
for py_file in "$REPO_DIR/bin/t3-chan-ptt" "$REPO_DIR/bin/t3-chan-tts" "$REPO_DIR/bin/t3-chan-control" "$REPO_DIR"/control/*.py; do
    if python3 -m py_compile "$py_file"; then
        ok "py_compile $(basename "$py_file")"
    else
        fail "py_compile $(basename "$py_file")"
    fi
done

# 3. CLI --version / --help checks
if "$REPO_DIR/bin/t3-chan" --version | grep -q "t3-chan "; then
    ok "t3-chan --version"
else
    fail "t3-chan --version"
fi

if "$REPO_DIR/bin/t3-chan-ptt" --version | grep -q "t3-chan-ptt "; then
    ok "t3-chan-ptt --version"
else
    fail "t3-chan-ptt --version"
fi

if "$REPO_DIR/bin/t3-chan-control" --version | grep -q "t3-chan-control "; then
    ok "t3-chan-control --version"
else
    fail "t3-chan-control --version"
fi

# 4. Dry-run install test
if "$REPO_DIR/install.sh" --dry-run --yes --no-avatar >/dev/null 2>&1; then
    ok "install.sh --dry-run --yes --no-avatar"
else
    fail "install.sh --dry-run --yes --no-avatar"
fi

# 5. Isolated prefix install + uninstall test (no system deps, no downloads)
TMP_ROOT="$(mktemp -d)"
trap 'rm -rf "$TMP_ROOT"' EXIT
if XDG_CONFIG_HOME="$TMP_ROOT/cfg" XDG_DATA_HOME="$TMP_ROOT/data" \
   "$REPO_DIR/install.sh" --yes --prefix "$TMP_ROOT/local" --data-dir "$TMP_ROOT/data/t3-chan" \
   --no-system-deps --no-whisper --no-tts --no-avatar --no-systemd >/dev/null 2>&1; then
    if [[ -x "$TMP_ROOT/local/bin/t3-chan" && -x "$TMP_ROOT/local/bin/t3-chan-ptt" && -x "$TMP_ROOT/local/bin/t3-chan-tts" && -x "$TMP_ROOT/local/bin/t3-chan-control" && -f "$TMP_ROOT/data/t3-chan/control/daemon.py" && -f "$TMP_ROOT/cfg/t3-chan/config" ]]; then
        ok "isolated install creates binaries, control package, and config"
    else
        fail "isolated install missing expected files"
    fi
else
    fail "isolated install exited non-zero"
fi

if XDG_CONFIG_HOME="$TMP_ROOT/cfg" XDG_DATA_HOME="$TMP_ROOT/data" \
   "$REPO_DIR/install.sh" --uninstall --no-systemd --prefix "$TMP_ROOT/local" --data-dir "$TMP_ROOT/data/t3-chan" >/dev/null 2>&1; then
    if [[ ! -e "$TMP_ROOT/local/bin/t3-chan" && -f "$TMP_ROOT/cfg/t3-chan/config" ]]; then
        ok "uninstall removes binaries while preserving user config"
    else
        fail "uninstall left binaries or deleted config"
    fi
else
    fail "uninstall exited non-zero"
fi

# 6. C speech bubble & draw overlay build tests (when wayland-scanner + pkg-config available)
if command -v wayland-scanner >/dev/null 2>&1 && pkg-config --exists wayland-client cairo pangocairo wayland-protocols 2>/dev/null; then
    if make -C "$REPO_DIR/bubble" clean >/dev/null && make -C "$REPO_DIR/bubble" >/dev/null && "$REPO_DIR/bubble/t3-chan-bubble" --version | grep -q "t3-chan-bubble" && make -C "$REPO_DIR/bubble" clean >/dev/null; then
        ok "t3-chan-bubble builds cleanly with zero errors"
    else
        fail "t3-chan-bubble build failed"
    fi
    if make -C "$REPO_DIR/draw" clean >/dev/null && make -C "$REPO_DIR/draw" >/dev/null && "$REPO_DIR/draw/t3-chan-draw" --version | grep -q "t3-chan-draw" && make -C "$REPO_DIR/draw" clean >/dev/null; then
        ok "t3-chan-draw builds cleanly with zero errors"
    else
        fail "t3-chan-draw build failed"
    fi
else
    echo "[SKIP] Wayland/Cairo dev libs not present; skipping C overlay compile tests"
fi

# 7. Python unit tests for voice command parsing & portability
python3 - "$REPO_DIR/bin/t3-chan" <<'EOF'
import re, sys

script = open(sys.argv[1]).read()
assert not re.search(r"/home/[a-zA-Z0-9._-]+/", script), "Hardcoded /home/<user>/ found in bin/t3-chan!"
assert "/mnt/" not in script, "Hardcoded /mnt/ path found in bin/t3-chan!"
EOF
ok "unit assertions on bin/t3-chan"

# 8. Strict PII / personal-path leak scan across repository files
LEAK_HITS=$(grep -rnE '/home/[a-zA-Z0-9._-]+/|/mnt/[a-zA-Z0-9._-]+|[a-zA-Z0-9._%+-]+@(gmail|proton|hotmail|outlook)\.[a-z]+|mcp:[0-9a-f]{8}-[0-9a-f]{4}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}' \
    "$REPO_DIR/bin" "$REPO_DIR/bubble" "$REPO_DIR/draw" "$REPO_DIR/config" "$REPO_DIR/control" "$REPO_DIR/systemd" \
    "$REPO_DIR/install.sh" "$REPO_DIR/doctor.sh" "$REPO_DIR/README.md" "$REPO_DIR/AGENT_INSTALL.md" "$REPO_DIR/docs" 2>/dev/null || true)
if [[ -z $LEAK_HITS ]]; then
    ok "zero personal/secret leaks across repository"
else
    echo "$LEAK_HITS" >&2
    fail "personal/secret leak detected!"
fi

echo ""
echo "Results: $PASS passed, $FAIL failed"
[[ $FAIL -eq 0 ]]
