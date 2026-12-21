#!/usr/bin/env bash
# t3-chan-doctor — Self-diagnostic healthcheck for t3-chan installations.

set -uo pipefail

XDG_CONFIG_HOME="${XDG_CONFIG_HOME:-$HOME/.config}"
XDG_DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/tmp}"

CONFIG_FILE="${T3_CHAN_CONFIG:-$XDG_CONFIG_HOME/t3-chan/config}"
DATA_DIR="${T3_CHAN_DATA_DIR:-$XDG_DATA_HOME/t3-chan}"
[[ -r $CONFIG_FILE ]] && source "$CONFIG_FILE"

PASS=0
WARN=0
FAIL=0

ok()   { printf '  [OK]   %s\n' "$*"; PASS=$((PASS + 1)); }
warn() { printf '  [WARN] %s\n' "$*"; WARN=$((WARN + 1)); }
fail() { printf '  [FAIL] %s\n' "$*"; FAIL=$((FAIL + 1)); }

echo "=== t3-chan doctor ==="
echo "Config:   $CONFIG_FILE"
echo "Data dir: $DATA_DIR"
echo "Session:  ${XDG_SESSION_TYPE:-unknown} (${XDG_CURRENT_DESKTOP:-unknown})"
echo ""

# 1. Core CLI tools
for cmd in python3 pw-record pw-play ffmpeg ffprobe; do
    if command -v "$cmd" >/dev/null 2>&1; then
        ok "Found $cmd ($(command -v "$cmd"))"
    else
        fail "Missing required command: $cmd"
    fi
done

if command -v notify-send >/dev/null 2>&1; then
    ok "Found notify-send"
else
    warn "notify-send missing (desktop notifications disabled)"
fi

# 2. T3 Code CLI
T3_BIN="${T3CODE_CLI_PATH:-$HOME/.t3/bin/t3}"
[[ -x $T3_BIN ]] || T3_BIN="$(command -v t3 || true)"
if [[ -n $T3_BIN && -x $T3_BIN ]]; then
    ok "Found T3 Code CLI ($T3_BIN)"
else
    fail "T3 Code CLI (t3) not found in PATH or ~/.t3/bin/t3"
fi

# 3. Input group & evdev permissions
if id -nG 2>/dev/null | tr ' ' '\n' | grep -qx input; then
    ok "User '$USER' is in 'input' group"
else
    fail "User '$USER' is NOT in 'input' group (run: sudo usermod -aG input \"\$USER\" and re-login)"
fi

if ls /dev/input/event* >/dev/null 2>&1 && [[ -r /dev/input/event0 || $(find /dev/input -maxdepth 1 -name 'event*' -readable 2>/dev/null | wc -l) -gt 0 ]]; then
    ok "Readable /dev/input/event* devices available"
else
    warn "No readable /dev/input/event* devices (re-login after adding to input group)"
fi

# 4. whisper.cpp
WDIR="${WHISPER_DIR:-}"
if [[ -z $WDIR ]]; then
    if [[ -x "$DATA_DIR/whisper.cpp/build/bin/whisper-cli" ]]; then
        WDIR="$DATA_DIR/whisper.cpp"
    elif [[ -x "$HOME/whisper.cpp/build/bin/whisper-cli" ]]; then
        WDIR="$HOME/whisper.cpp"
    elif [[ -d "$DATA_DIR/whisper.cpp" ]]; then
        WDIR="$DATA_DIR/whisper.cpp"
    elif [[ -d "$HOME/whisper.cpp" ]]; then
        WDIR="$HOME/whisper.cpp"
    else
        WDIR="$DATA_DIR/whisper.cpp"
    fi
fi
WCLI="${WHISPER_CLI:-$WDIR/build/bin/whisper-cli}"
[[ -x $WCLI ]] || WCLI="$HOME/whisper.cpp/build/bin/whisper-cli"
[[ -x $WCLI ]] || WCLI="$(command -v whisper-cli || true)"
if [[ -n $WCLI && -x $WCLI ]]; then
    ok "Found whisper-cli ($WCLI)"
else
    warn "whisper-cli not found (STT requires whisper.cpp)"
fi

WMOD="${WHISPER_MODEL:-$WDIR/models/ggml-small.bin}"
if [[ -r $WMOD ]]; then
    ok "Found Whisper model ($WMOD)"
else
    warn "Whisper model missing ($WMOD)"
fi

# 5. Kokoro TTS
VPY="$DATA_DIR/venv/bin/python"
if [[ -x $VPY ]] && "$VPY" -c "import kokoro_onnx, soundfile, numpy" >/dev/null 2>&1; then
    ok "Kokoro-82M Python venv ready ($VPY)"
else
    warn "Kokoro-82M venv not ready at $VPY (TTS requires kokoro-onnx)"
fi

if [[ -r "$DATA_DIR/models/kokoro-v1.0.onnx" && -r "$DATA_DIR/models/voices-v1.0.bin" ]]; then
    ok "Kokoro-82M ONNX model & voices present"
else
    warn "Kokoro-82M model files missing in $DATA_DIR/models/"
fi

# 6. Wayland overlay / avatar
if [[ ${AVATAR_ENABLED:-1} -eq 1 ]]; then
    if command -v t3-chan-bubble >/dev/null 2>&1 || [[ -x "$HOME/.local/bin/t3-chan-bubble" ]]; then
        ok "t3-chan-bubble binary installed"
    else
        warn "t3-chan-bubble not installed"
    fi
    if command -v waifuland >/dev/null 2>&1 || [[ -x "$HOME/.local/bin/waifuland" ]]; then
        ok "waifuland binary installed"
    else
        warn "waifuland not installed (avatar disabled until installed)"
    fi
fi

# 7. Pilot Desktop Control (/dev/uinput, evdev/PIL, screenshot backend)
if [[ ${CONTROL_ENABLED:-1} -eq 1 ]]; then
    if [[ -w /dev/uinput ]]; then
        ok "/dev/uinput is writable (zero-spawn kernel input ready)"
    else
        warn "/dev/uinput is not writable (ensure user is in 'input' group or add udev rule: KERNEL==\"uinput\", GROUP=\"input\", MODE=\"0660\")"
    fi
    if python3 -c "import evdev, PIL" >/dev/null 2>&1; then
        ok "Python control deps ready (evdev, PIL)"
    else
        warn "Missing python-evdev or python-pillow (required for t3-chan-control)"
    fi
    SHOT_BACKEND=""
    for sb in niri grim spectacle scrot ffmpeg; do
        if command -v "$sb" >/dev/null 2>&1; then
            SHOT_BACKEND="$sb"
            break
        fi
    done
    if [[ -n $SHOT_BACKEND ]]; then
        ok "Screenshot backend available ($SHOT_BACKEND)"
    else
        warn "No screenshot backend found (install grim, niri, spectacle, scrot, or ffmpeg)"
    fi
fi

echo ""
echo "Summary: $PASS passed, $WARN warnings, $FAIL failures"
[[ $FAIL -eq 0 ]]
