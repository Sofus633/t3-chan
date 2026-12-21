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
for py_file in "$REPO_DIR/bin/t3-chan-daemon" "$REPO_DIR/bin/t3-chan-ptt" "$REPO_DIR/bin/t3-chan-tts" "$REPO_DIR/bin/t3-chan-control" "$REPO_DIR"/control/*.py; do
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

if "$REPO_DIR/bin/t3-chan-daemon" --version | grep -q "t3-chan-daemon "; then
    ok "t3-chan-daemon --version"
else
    fail "t3-chan-daemon --version"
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
    if [[ -x "$TMP_ROOT/local/bin/t3-chan" && -x "$TMP_ROOT/local/bin/t3-chan-daemon" && -x "$TMP_ROOT/local/bin/t3-chan-ptt" && -x "$TMP_ROOT/local/bin/t3-chan-tts" && -x "$TMP_ROOT/local/bin/t3-chan-control" && -f "$TMP_ROOT/data/t3-chan/control/daemon.py" && -f "$TMP_ROOT/cfg/t3-chan/config" ]]; then
        ok "isolated install creates binaries, control package, and config"
    else
        fail "isolated install missing expected files"
    fi
else
    fail "isolated install exited non-zero"
fi

if XDG_CONFIG_HOME="$TMP_ROOT/cfg" XDG_DATA_HOME="$TMP_ROOT/data" \
   "$REPO_DIR/install.sh" --uninstall --no-systemd --prefix "$TMP_ROOT/local" --data-dir "$TMP_ROOT/data/t3-chan" >/dev/null 2>&1; then
    if [[ ! -e "$TMP_ROOT/local/bin/t3-chan" && ! -e "$TMP_ROOT/local/bin/t3-chan-daemon" && -f "$TMP_ROOT/cfg/t3-chan/config" ]]; then
        ok "uninstall removes binaries while preserving user config"
    else
        fail "uninstall left binaries or deleted config"
    fi
else
    fail "uninstall exited non-zero"
fi

# 5b. Unified daemon supervisor tests (dry-run, crash restart, clean SIGTERM)
DAEMON_TMP="$TMP_ROOT/daemon-test"
mkdir -p "$DAEMON_TMP/bin"
cat >"$DAEMON_TMP/bin/t3-chan-ptt" <<'MOCKPTT'
#!/usr/bin/env bash
echo "start" >> "${DAEMON_TEST_LOG:?}"
if [[ ! -f "${DAEMON_TEST_ONCE:?}" ]]; then
    touch "$DAEMON_TEST_ONCE"
    exit 1
fi
sleep 30
MOCKPTT
cat >"$DAEMON_TMP/bin/t3-chan-control" <<'MOCKCTL'
#!/usr/bin/env bash
echo "control $*" >> "${DAEMON_TEST_LOG:?}"
sleep 30
MOCKCTL
chmod +x "$DAEMON_TMP/bin/t3-chan-ptt" "$DAEMON_TMP/bin/t3-chan-control"
cat >"$DAEMON_TMP/config" <<'DCFG'
CONTROL_ENABLED=1
BUBBLE_ENABLED=0
AVATAR_ENABLED=0
DCFG

if "$REPO_DIR/bin/t3-chan-daemon" --dry-run --config "$DAEMON_TMP/config" --bin-dir "$DAEMON_TMP/bin" \
   | grep -q "^ptt: $DAEMON_TMP/bin/t3-chan-ptt$"; then
    ok "t3-chan-daemon --dry-run resolves enabled components"
else
    fail "t3-chan-daemon --dry-run failed"
fi

DAEMON_TEST_LOG="$DAEMON_TMP/events.log" \
DAEMON_TEST_ONCE="$DAEMON_TMP/once" \
"$REPO_DIR/bin/t3-chan-daemon" --config "$DAEMON_TMP/config" --bin-dir "$DAEMON_TMP/bin" \
    --only ptt,control --restart-delay 0.1 >/dev/null 2>&1 &
SUP_PID=$!
for _ in {1..40}; do
    if [[ -f "$DAEMON_TMP/events.log" ]] && [[ $(grep -c '^start$' "$DAEMON_TMP/events.log") -ge 2 ]] && grep -q '^control daemon$' "$DAEMON_TMP/events.log"; then
        break
    fi
    sleep 0.1
done
kill -TERM "$SUP_PID" 2>/dev/null || true
wait "$SUP_PID" 2>/dev/null || true
if [[ $(grep -c '^start$' "$DAEMON_TMP/events.log" 2>/dev/null || echo 0) -ge 2 ]] && grep -q '^control daemon$' "$DAEMON_TMP/events.log" 2>/dev/null; then
    ok "t3-chan-daemon supervises children, restarts on crash, and exits cleanly on SIGTERM"
else
    fail "t3-chan-daemon supervision test failed"
fi

# Clean exit (code 0) must NOT respawn (e.g. closing Waifuland via context menu)
cat >"$DAEMON_TMP/bin/waifuland" <<'MOCKWAIFU'
#!/usr/bin/env bash
echo "waifu-start" >> "${DAEMON_TEST_CLEAN_LOG:?}"
exit 0
MOCKWAIFU
chmod +x "$DAEMON_TMP/bin/waifuland"
cat >"$DAEMON_TMP/clean.config" <<'DCFG2'
CONTROL_ENABLED=0
BUBBLE_ENABLED=0
AVATAR_ENABLED=1
TTS_ENABLED=0
WHISPER_SERVER_ENABLED=0
DCFG2
WAYLAND_DISPLAY="wayland-test" \
DAEMON_TEST_CLEAN_LOG="$DAEMON_TMP/clean.log" \
"$REPO_DIR/bin/t3-chan-daemon" --config "$DAEMON_TMP/clean.config" --bin-dir "$DAEMON_TMP/bin" \
    --only waifuland --restart-delay 0.1 >/dev/null 2>&1 &
CLEAN_PID=$!
sleep 0.6
kill -TERM "$CLEAN_PID" 2>/dev/null || true
wait "$CLEAN_PID" 2>/dev/null || true
if [[ $(grep -c '^waifu-start$' "$DAEMON_TMP/clean.log" 2>/dev/null || echo 0) -eq 1 ]]; then
    ok "t3-chan-daemon does not respawn children that exit cleanly (code 0)"
else
    fail "t3-chan-daemon respawned a child after clean exit (code 0)"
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
assert "BUSY_DEFAULT_SUBAGENT=1" in script, "BUSY_DEFAULT_SUBAGENT should default to 1"
EOF
ok "unit assertions on bin/t3-chan"

# 7b. End-to-end routing tests with isolated mock t3 CLI (no live server / TTS)
ROUTING_TMP="$(mktemp -d)"
cat >"$ROUTING_TMP/mock-t3" <<'MOCK'
#!/usr/bin/env bash
set -euo pipefail
LOG_FILE="${MOCK_T3_LOG:?}"
STATE_FILE="${MOCK_T3_STATE:?}"
sub1="${1:-}"; sub2="${2:-}"
shift 2 || true
printf 'CMD: %s %s %s\n' "$sub1" "$sub2" "$*" >>"$LOG_FILE"
if [[ $sub1 == "thread" && $sub2 == "show" ]]; then
    tid="${1:-}"
    mode=$(cat "$STATE_FILE" 2>/dev/null || echo "idle")
    if [[ $mode == "unreachable" ]]; then
        echo "Could not reach the T3 Code server at http://127.0.0.1:3773. HTTP 503." >&2
        exit 1
    elif [[ $mode == "missing" ]]; then
        echo "Thread $tid is no longer available." >&2
        exit 1
    elif [[ $mode == "busy" ]]; then
        printf '{"thread":{"threadId":"%s","status":"running","activeRunId":"run:1","runCount":1,"archived":false},"messages":[]}\n' "$tid"
    else
        printf '{"thread":{"threadId":"%s","status":"completed","activeRunId":null,"runCount":1,"archived":false},"messages":[{"role":"assistant","text":"Mock reply"}]}\n' "$tid"
    fi
elif [[ $sub1 == "thread" && $sub2 == "send" ]]; then
    tid="${1:-}"
    payload=$(cat)
    printf 'SEND_PAYLOAD[%s]: %s\n' "$tid" "$(printf '%s' "$payload" | tr '\n' ' ')" >>"$LOG_FILE"
    printf '{"threadId":"%s","reply":"Sent to %s"}\n' "$tid" "$tid"
elif [[ $sub1 == "thread" && $sub2 == "start" ]]; then
    payload=$(cat)
    new_id="${MOCK_T3_NEW_ID:-mcp:11111111-2222-3333-4444-555555555555}"
    printf 'START_PAYLOAD: %s\n' "$(printf '%s' "$payload" | tr '\n' ' ')" >>"$LOG_FILE"
    printf '{"threadId":"%s"}\n' "$new_id"
fi
MOCK
chmod +x "$ROUTING_TMP/mock-t3"
cat >"$ROUTING_TMP/config" <<'CFG'
TTS_ENABLED=0
TTS_ACK_ENABLED=0
AVATAR_ENABLED=0
BUBBLE_ENABLED=0
BUSY_DEFAULT_SUBAGENT=1
VOICE_HINT=1
CFG

run_mock_chan() {
    XDG_CONFIG_HOME="$ROUTING_TMP/cfg" \
    XDG_STATE_HOME="$ROUTING_TMP/state" \
    XDG_RUNTIME_DIR="$ROUTING_TMP/run" \
    T3_CHAN_CONFIG="$ROUTING_TMP/config" \
    T3CODE_CLI_PATH="$ROUTING_TMP/mock-t3" \
    MOCK_T3_LOG="$ROUTING_TMP/t3.log" \
    MOCK_T3_STATE="$ROUTING_TMP/t3.state" \
    "$REPO_DIR/bin/t3-chan" "$@" >/dev/null 2>&1
}

# Case A: First message starts a thread (without --wait), saves current_thread, injects updated voice hint
echo "idle" >"$ROUTING_TMP/t3.state"
MOCK_T3_NEW_ID="mcp:aaaaaaaa-1111-2222-3333-444444444444" run_mock_chan send "Hello there"
CUR_TID=$(cat "$ROUTING_TMP/state/t3-chan/current_thread" 2>/dev/null || true)
if [[ $CUR_TID == "mcp:aaaaaaaa-1111-2222-3333-444444444444" ]] \
   && grep -q "When the main thread is free, handle the request directly in the main thread" "$ROUTING_TMP/t3.log" \
   && ! grep -q "thread start .*--wait" "$ROUTING_TMP/t3.log"; then
    ok "routing: initial session starts non-blocking and saves current_thread"
else
    fail "routing: initial session start failed (tid=$CUR_TID)"
fi

# Case B: Main thread free -> goes directly to main thread (no subagent wrapper, no new thread)
: >"$ROUTING_TMP/t3.log"
echo "idle" >"$ROUTING_TMP/t3.state"
run_mock_chan send "Follow up question"
if grep -q "SEND_PAYLOAD\[mcp:aaaaaaaa-1111-2222-3333-444444444444\]: Follow up question$" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread start" "$ROUTING_TMP/t3.log"; then
    ok "routing: free main thread handles message directly in same session"
else
    fail "routing: free main thread did not route directly"
fi

# Case C: Main thread busy -> runs immediately in parallel (never queues via thread send, keeps current_thread)
: >"$ROUTING_TMP/t3.log"
echo "busy" >"$ROUTING_TMP/t3.state"
MOCK_T3_NEW_ID="mcp:bbbbbbbb-1111-2222-3333-444444444444" run_mock_chan send "Do this while busy"
CUR_TID=$(cat "$ROUTING_TMP/state/t3-chan/current_thread" 2>/dev/null || true)
if grep -q "CMD: thread start" "$ROUTING_TMP/t3.log" \
   && grep -q "Parallel voice task:" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread send" "$ROUTING_TMP/t3.log" \
   && [[ $CUR_TID == "mcp:aaaaaaaa-1111-2222-3333-444444444444" ]]; then
    ok "routing: busy main thread runs parallel task without queuing and preserves current_thread"
else
    fail "routing: busy main thread queued or overwrote current_thread (tid=$CUR_TID)"
fi

# Case D: Transient T3 server error (503) -> keeps current_thread intact (does not start new session)
: >"$ROUTING_TMP/t3.log"
echo "unreachable" >"$ROUTING_TMP/t3.state"
run_mock_chan send "Are you there" || true
CUR_TID=$(cat "$ROUTING_TMP/state/t3-chan/current_thread" 2>/dev/null || true)
if [[ $CUR_TID == "mcp:aaaaaaaa-1111-2222-3333-444444444444" ]] && ! grep -q "CMD: thread start" "$ROUTING_TMP/t3.log"; then
    ok "routing: transient server error preserves current_thread without creating a new session"
else
    fail "routing: transient server error wiped current_thread or created a new session"
fi

# Case E: Explicit sub-agent when free -> nested sub-agent in SAME session; when busy -> parallel (no queue)
: >"$ROUTING_TMP/t3.log"
echo "idle" >"$ROUTING_TMP/t3.state"
run_mock_chan send "sub-agent audit tests"
if grep -q "SEND_PAYLOAD\[mcp:aaaaaaaa-1111-2222-3333-444444444444\]: \[Sub-agent request:" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread start" "$ROUTING_TMP/t3.log"; then
    ok "routing: explicit sub-agent on free thread runs nested in same session"
else
    fail "routing: explicit sub-agent on free thread failed"
fi

: >"$ROUTING_TMP/t3.log"
echo "busy" >"$ROUTING_TMP/t3.state"
MOCK_T3_NEW_ID="mcp:cccccccc-1111-2222-3333-444444444444" run_mock_chan send "sub-agent check logs"
CUR_TID=$(cat "$ROUTING_TMP/state/t3-chan/current_thread" 2>/dev/null || true)
if grep -q "CMD: thread start" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread send" "$ROUTING_TMP/t3.log" \
   && [[ $CUR_TID == "mcp:aaaaaaaa-1111-2222-3333-444444444444" ]]; then
    ok "routing: explicit sub-agent on busy thread runs in parallel without queuing"
else
    fail "routing: explicit sub-agent on busy thread queued or overwrote current_thread"
fi

# Case F: Explanation requests route with [Explanation mode: ...] wrapper
: >"$ROUTING_TMP/t3.log"
echo "idle" >"$ROUTING_TMP/t3.state"
run_mock_chan send "explanation mode how auth middleware works"
if grep -q "SEND_PAYLOAD\[mcp:aaaaaaaa-1111-2222-3333-444444444444\]: \[Explanation mode:" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread start" "$ROUTING_TMP/t3.log"; then
    ok "routing: explanation mode prefix wraps prompt in active session"
else
    fail "routing: explanation mode prefix failed"
fi

: >"$ROUTING_TMP/t3.log"
echo "idle" >"$ROUTING_TMP/t3.state"
run_mock_chan send "Okay, can you please explain a linked list"
if grep -q "SEND_PAYLOAD\[mcp:aaaaaaaa-1111-2222-3333-444444444444\]: \[Explanation mode:" "$ROUTING_TMP/t3.log" \
   && grep -q "MUST visually explain" "$ROUTING_TMP/t3.log" \
   && grep -q "a linked list" "$ROUTING_TMP/t3.log" \
   && ! grep -q "CMD: thread start" "$ROUTING_TMP/t3.log"; then
    ok "routing: plain explain request uses visual explanation mode"
else
    fail "routing: plain explain request was not wrapped as explanation mode"
fi

# Case G: parse_voice_command checks for EXPLAIN & CLEAR_DRAW (EN + FR) and non-hijack of normal questions
python3 - "$REPO_DIR/bin/t3-chan" <<'EOF'
import subprocess, sys

chan = sys.argv[1]
def parse(text):
    res = subprocess.run(
        ["bash", "-c", f'eval "$(sed -n "/^parse_voice_command()/,/^}}/p" "{chan}")"; parse_voice_command "$1"', "--", text],
        capture_output=True, text=True, check=True,
    )
    lines = res.stdout.splitlines()
    return (lines[0] if lines else "", "\n".join(lines[1:]))

assert parse("explanation mode show the call graph") == ("EXPLAIN", "show the call graph")
assert parse("explain on screen how this works") == ("EXPLAIN", "how this works")
assert parse("mode explication montre le flux") == ("EXPLAIN", "montre le flux")
assert parse("clear drawings")[0] == "CLEAR_DRAW"
assert parse("efface le dessin")[0] == "CLEAR_DRAW"
assert parse("explain closures in javascript") == ("EXPLAIN", "closures in javascript")
assert parse("write a function that explains closures")[0] == "KEEP"
EOF
ok "parse_voice_command handles EXPLAIN & CLEAR_DRAW without hijacking normal chat"

# Case H: t3-chan explain --dry-run CLI dispatch
if "$REPO_DIR/bin/t3-chan" explain --dry-run --json '{"steps":[{"say":"Hi","draw":[{"type":"circle","x":500,"y":500,"r":40}]}]}' | grep -q '"steps_run": 1'; then
    ok "t3-chan explain --dry-run CLI dispatch"
else
    fail "t3-chan explain --dry-run CLI dispatch"
fi

# Case I: whisper.cpp discovery falls back to $HOME/whisper.cpp when $DATA_DIR/whisper.cpp is absent
WHISPER_TMP="$(mktemp -d)"
mkdir -p "$WHISPER_TMP/home/whisper.cpp/build/bin" "$WHISPER_TMP/home/whisper.cpp/models" \
         "$WHISPER_TMP/xdg-cfg/t3-chan" "$WHISPER_TMP/xdg-data/t3-chan"
printf '#!/usr/bin/env bash\nexit 0\n' >"$WHISPER_TMP/home/whisper.cpp/build/bin/whisper-cli"
chmod +x "$WHISPER_TMP/home/whisper.cpp/build/bin/whisper-cli"
printf 'dummy' >"$WHISPER_TMP/home/whisper.cpp/models/ggml-small.bin"
DOCTOR_OUT=$(HOME="$WHISPER_TMP/home" XDG_CONFIG_HOME="$WHISPER_TMP/xdg-cfg" XDG_DATA_HOME="$WHISPER_TMP/xdg-data" \
    "$REPO_DIR/doctor.sh" 2>&1 || true)
if grep -q "Found whisper-cli ($WHISPER_TMP/home/whisper.cpp/build/bin/whisper-cli)" <<<"$DOCTOR_OUT" \
   && grep -q "Found Whisper model ($WHISPER_TMP/home/whisper.cpp/models/ggml-small.bin)" <<<"$DOCTOR_OUT"; then
    ok "doctor.sh discovers fallback \$HOME/whisper.cpp"
else
    fail "doctor.sh did not discover fallback \$HOME/whisper.cpp"
fi

# Case J: t3-chan-daemon --dry-run plans warm whisper-server and t3-chan-tts --daemon when present
mkdir -p "$WHISPER_TMP/bin" "$WHISPER_TMP/xdg-data/t3-chan/models"
printf '#!/usr/bin/env bash\nexit 0\n' >"$WHISPER_TMP/home/whisper.cpp/build/bin/whisper-server"
printf '#!/usr/bin/env bash\nexit 0\n' >"$WHISPER_TMP/bin/t3-chan-tts"
chmod +x "$WHISPER_TMP/home/whisper.cpp/build/bin/whisper-server" "$WHISPER_TMP/bin/t3-chan-tts"
printf 'dummy' >"$WHISPER_TMP/xdg-data/t3-chan/models/kokoro-v1.0.onnx"
PLAN_OUT=$(HOME="$WHISPER_TMP/home" XDG_CONFIG_HOME="$WHISPER_TMP/xdg-cfg" XDG_DATA_HOME="$WHISPER_TMP/xdg-data" \
    "$REPO_DIR/bin/t3-chan-daemon" --dry-run --config "$WHISPER_TMP/xdg-cfg/t3-chan/config" --bin-dir "$WHISPER_TMP/bin" 2>&1 || true)
if grep -q "^whisper: $WHISPER_TMP/home/whisper.cpp/build/bin/whisper-server " <<<"$PLAN_OUT" \
   && grep -q "^tts: $WHISPER_TMP/bin/t3-chan-tts --daemon$" <<<"$PLAN_OUT"; then
    ok "t3-chan-daemon --dry-run plans warm whisper-server and tts daemon"
else
    fail "t3-chan-daemon --dry-run did not plan whisper/tts daemons"
fi
rm -rf "$WHISPER_TMP"

rm -rf "$ROUTING_TMP"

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
