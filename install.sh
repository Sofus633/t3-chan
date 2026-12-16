#!/usr/bin/env bash
# t3-chan multi-distro installer (human & AI-agent friendly)
# Supports: Arch/CachyOS/Manjaro, Debian/Ubuntu, Fedora, openSUSE, NixOS (via --no-system-deps)

set -euo pipefail

REPO_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
PREFIX="${HOME}/.local"
BIN_DIR=""
DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/t3-chan"
CONFIG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/t3-chan"
SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"

WHISPER_MODEL_NAME="small"
WAIFULAND_REPO="https://github.com/shinkuan/Waifuland.git"
WAIFULAND_BRANCH="wlr-layer-shell"
WAIFULAND_COMMIT="f63acf425ee0b739ae0a3a0d939d5a699e775adf"
WHISPER_REPO="https://github.com/ggml-org/whisper.cpp.git"
KOKORO_MODEL_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx"
KOKORO_VOICES_URL="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin"

NON_INTERACTIVE=0
DRY_RUN=0
DO_SYSTEM_DEPS=1
DO_WHISPER=1
DO_TTS=1
DO_AVATAR=1
DO_CONTROL=1
ACCEPT_LIVE2D_EULA=0
DO_SYSTEMD=1
COMPAT_SYMLINKS=0
DO_UNINSTALL=0

info()  { printf '\033[1;34m[t3-chan]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[  ok   ]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[ warn  ]\033[0m %s\n' "$*" >&2; }
err()   { printf '\033[1;31m[ error ]\033[0m %s\n' "$*" >&2; }

run() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '[dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

usage() {
    cat <<EOF
t3-chan installer — Easy setup for humans and AI agents on Linux

Usage: ./install.sh [OPTIONS]

Options:
  -y, --yes                  Non-interactive mode (no prompts; requires --accept-live2d-eula for Waifuland)
  --dry-run                  Print commands without modifying the system
  --prefix <dir>             Install prefix for binaries (default: ~/.local)
  --data-dir <dir>           Data dir for venv, models, whisper.cpp, Waifuland (default: ~/.local/share/t3-chan)
  --whisper-model <name>     GGML model: tiny, base, small, medium, large-v3-turbo (default: small)
  --no-system-deps           Skip distro package installation
  --no-whisper               Skip building whisper.cpp and downloading Whisper models
  --no-tts                   Skip Python venv and Kokoro-82M ONNX TTS setup
  --no-avatar                Skip Waifuland Live2D avatar and Wayland speech bubble (voice-only mode)
  --no-control               Skip Pilot low-latency desktop control (t3-chan-control & daemon)
  --accept-live2d-eula       Acknowledge Live2D Cubism SDK proprietary license terms for Waifuland
  --no-systemd               Do not install/enable systemd user services
  --compat-t3-voice          Create t3-voice* compatibility symlinks alongside t3-chan*
  --uninstall                Remove installed t3-chan binaries and systemd user services
  -h, --help                 Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        -y|--yes) NON_INTERACTIVE=1 ;;
        --dry-run) DRY_RUN=1 ;;
        --prefix) PREFIX="$2"; shift ;;
        --data-dir) DATA_DIR="$2"; shift ;;
        --whisper-model) WHISPER_MODEL_NAME="$2"; shift ;;
        --no-system-deps) DO_SYSTEM_DEPS=0 ;;
        --no-whisper) DO_WHISPER=0 ;;
        --no-tts) DO_TTS=0 ;;
        --no-avatar) DO_AVATAR=0 ;;
        --no-control) DO_CONTROL=0 ;;
        --accept-live2d-eula) ACCEPT_LIVE2D_EULA=1 ;;
        --no-systemd) DO_SYSTEMD=0 ;;
        --compat-t3-voice) COMPAT_SYMLINKS=1 ;;
        --uninstall) DO_UNINSTALL=1 ;;
        -h|--help) usage; exit 0 ;;
        *) err "Unknown option: $1"; usage >&2; exit 2 ;;
    esac
    shift
done

BIN_DIR="$PREFIX/bin"

detect_distro() {
    if [[ -r /etc/os-release ]]; then
        # shellcheck disable=SC1091
        source /etc/os-release
        local id_all="${ID:-} ${ID_LIKE:-}"
        case " $id_all " in
            *" arch "*|*" cachyos "*|*" manjaro "*|*" endeavouros "*) echo "arch" ;;
            *" debian "*|*" ubuntu "*|*" pop "*|*" linuxmint "*) echo "debian" ;;
            *" fedora "*|*" rhel "*|*" rocky "*|*" nobara "*) echo "fedora" ;;
            *" suse "*|*" opensuse "*) echo "opensuse" ;;
            *" nixos "*) echo "nixos" ;;
            *) echo "unknown" ;;
        esac
    else
        echo "unknown"
    fi
}

detect_compositor() {
    local desk="${XDG_CURRENT_DESKTOP:-} ${XDG_SESSION_DESKTOP:-}"
    local sess="${XDG_SESSION_TYPE:-}"
    if [[ -n ${NIRI_SOCKET:-} ]] || [[ ${desk,,} == *niri* ]]; then
        echo "niri"
    elif [[ -n ${HYPRLAND_INSTANCE_SIGNATURE:-} ]] || [[ ${desk,,} == *hyprland* ]]; then
        echo "hyprland"
    elif [[ -n ${SWAYSOCK:-} ]] || [[ ${desk,,} == *sway* ]]; then
        echo "sway"
    elif [[ ${desk,,} == *kde* || ${desk,,} == *plasma* ]]; then
        echo "kde"
    elif [[ ${desk,,} == *gnome* ]]; then
        echo "gnome"
    elif [[ ${sess,,} == "x11" ]]; then
        echo "x11"
    else
        echo "unknown"
    fi
}

do_uninstall() {
    info "Uninstalling t3-chan from $BIN_DIR..."
    if [[ $DO_SYSTEMD -eq 1 ]]; then
        for svc in t3-chan-ptt.service t3-chan-bubble.service t3-chan-draw.service t3-chan-control.service waifuland.service; do
            if command -v systemctl >/dev/null 2>&1; then
                run systemctl --user disable --now "$svc" 2>/dev/null || true
            fi
            run rm -f "$SYSTEMD_DIR/$svc"
        done
        if command -v systemctl >/dev/null 2>&1; then
            run systemctl --user daemon-reload 2>/dev/null || true
        fi
    fi
    for b in t3-chan t3-chan-ptt t3-chan-tts t3-chan-bubble t3-chan-draw t3-chan-control t3-chan-doctor t3-voice t3-voice-ptt t3-voice-tts t3-voice-bubble waifuland waifuland-ctl; do
        run rm -f "$BIN_DIR/$b"
    done
    ok "Removed t3-chan binaries$([[ $DO_SYSTEMD -eq 1 ]] && echo ' and systemd services')."
    info "Config ($CONFIG_DIR) and data ($DATA_DIR) were preserved. Delete manually if desired."
    exit 0
}

[[ $DO_UNINSTALL -eq 1 ]] && do_uninstall

DISTRO="$(detect_distro)"
COMPOSITOR="$(detect_compositor)"
info "Detected distro=$DISTRO, compositor=$COMPOSITOR, prefix=$PREFIX, data_dir=$DATA_DIR"

if [[ $DO_AVATAR -eq 1 && ($COMPOSITOR == "gnome" || $COMPOSITOR == "x11") ]]; then
    warn "Compositor '$COMPOSITOR' does not support wlr-layer-shell (required for Waifuland & Wayland speech bubble)."
    warn "Continuing with --no-avatar (voice-only mode). Use Niri, Hyprland, Sway, or KDE Wayland for the Live2D avatar."
    DO_AVATAR=0
fi

install_system_deps() {
    [[ $DO_SYSTEM_DEPS -eq 1 ]] || { info "Skipping system packages (--no-system-deps)"; return 0; }
    info "Installing system dependencies for distro '$DISTRO'..."
    case "$DISTRO" in
        arch)
            local pkgs=(git curl unzip cmake base-devel pkgconf python pipewire ffmpeg libnotify)
            [[ $DO_AVATAR -eq 1 ]] && pkgs+=(wayland wayland-protocols cairo pango libglvnd mesa)
            [[ $DO_CONTROL -eq 1 ]] && pkgs+=(python-evdev python-pillow)
            run sudo pacman -S --needed --noconfirm "${pkgs[@]}"
            ;;
        debian)
            local pkgs=(git curl unzip cmake build-essential pkg-config python3 python3-venv python3-pip pipewire-bin ffmpeg libnotify-bin)
            [[ $DO_AVATAR -eq 1 ]] && pkgs+=(libwayland-dev wayland-protocols libcairo2-dev libpango1.0-dev libegl1-mesa-dev libgles2-mesa-dev libgl1-mesa-dev)
            [[ $DO_CONTROL -eq 1 ]] && pkgs+=(python3-evdev python3-pil)
            run sudo apt-get update
            run sudo apt-get install -y "${pkgs[@]}"
            ;;
        fedora)
            local pkgs=(git curl unzip cmake gcc gcc-c++ make pkgconf-pkg-config python3 pipewire-utils ffmpeg libnotify)
            [[ $DO_AVATAR -eq 1 ]] && pkgs+=(wayland-devel wayland-protocols-devel cairo-devel pango-devel mesa-libEGL-devel mesa-libGL-devel)
            [[ $DO_CONTROL -eq 1 ]] && pkgs+=(python3-evdev python3-pillow)
            run sudo dnf install -y "${pkgs[@]}"
            ;;
        opensuse)
            local pkgs=(git curl unzip cmake gcc gcc-c++ make pkg-config python3 pipewire-tools ffmpeg libnotify-tools)
            [[ $DO_AVATAR -eq 1 ]] && pkgs+=(wayland-devel wayland-protocols-devel cairo-devel pango-devel Mesa-libEGL-devel Mesa-libGL-devel)
            [[ $DO_CONTROL -eq 1 ]] && pkgs+=(python3-evdev python3-Pillow)
            run sudo zypper --non-interactive install "${pkgs[@]}"
            ;;
        nixos)
            warn "NixOS detected — skipping imperative package install. See AGENT_INSTALL.md for the nix-shell / flake packages."
            ;;
        *)
            warn "Unknown distro '$DISTRO' — please install git, curl, cmake, gcc/g++, python3, pipewire (pw-record/pw-play), ffmpeg, libnotify, wayland/cairo/pango dev headers manually."
            ;;
    esac
}

install_core_bins() {
    info "Installing t3-chan executables to $BIN_DIR..."
    run mkdir -p "$BIN_DIR" "$CONFIG_DIR" "$DATA_DIR"
    for f in t3-chan t3-chan-ptt t3-chan-tts; do
        run install -Dm755 "$REPO_DIR/bin/$f" "$BIN_DIR/$f"
    done
    if [[ $DO_CONTROL -eq 1 ]]; then
        run install -Dm755 "$REPO_DIR/bin/t3-chan-control" "$BIN_DIR/t3-chan-control"
        run mkdir -p "$DATA_DIR/control"
        for pyf in "$REPO_DIR"/control/*.py; do
            run install -Dm644 "$pyf" "$DATA_DIR/control/$(basename "$pyf")"
        done
    fi
    run install -Dm755 "$REPO_DIR/doctor.sh" "$BIN_DIR/t3-chan-doctor"

    if [[ $COMPAT_SYMLINKS -eq 1 ]]; then
        run ln -sf "$BIN_DIR/t3-chan" "$BIN_DIR/t3-voice"
        run ln -sf "$BIN_DIR/t3-chan-ptt" "$BIN_DIR/t3-voice-ptt"
        run ln -sf "$BIN_DIR/t3-chan-tts" "$BIN_DIR/t3-voice-tts"
    fi

    if [[ ! -f "$CONFIG_DIR/config" ]]; then
        run install -Dm644 "$REPO_DIR/config/config.example" "$CONFIG_DIR/config"
        if [[ $DRY_RUN -eq 0 ]]; then
            sed -i "s|^WHISPER_MODEL=.*|WHISPER_MODEL=\"$DATA_DIR/whisper.cpp/models/ggml-${WHISPER_MODEL_NAME}.bin\"|" "$CONFIG_DIR/config"
            sed -i "s|^WHISPER_DIR=.*|WHISPER_DIR=\"$DATA_DIR/whisper.cpp\"|" "$CONFIG_DIR/config"
            sed -i "s|^WHISPER_VAD_MODEL=.*|WHISPER_VAD_MODEL=\"$DATA_DIR/whisper.cpp/models/ggml-silero-v6.2.0.bin\"|" "$CONFIG_DIR/config"
            if [[ $DO_AVATAR -eq 0 ]]; then
                sed -i "s|^AVATAR_ENABLED=.*|AVATAR_ENABLED=0|" "$CONFIG_DIR/config"
                sed -i "s|^BUBBLE_ENABLED=.*|BUBBLE_ENABLED=0|" "$CONFIG_DIR/config"
            elif [[ $ACCEPT_LIVE2D_EULA -ne 1 && $NON_INTERACTIVE -eq 1 ]]; then
                sed -i "s|^AVATAR_ENABLED=.*|AVATAR_ENABLED=0|" "$CONFIG_DIR/config"
            fi
            if [[ $DO_CONTROL -eq 0 ]]; then
                sed -i "s|^CONTROL_ENABLED=.*|CONTROL_ENABLED=0|" "$CONFIG_DIR/config"
            fi
        fi
        ok "Created default config at $CONFIG_DIR/config"
    else
        info "Keeping existing config at $CONFIG_DIR/config"
    fi
}

install_whisper() {
    [[ $DO_WHISPER -eq 1 ]] || { info "Skipping whisper.cpp (--no-whisper)"; return 0; }
    local wdir="$DATA_DIR/whisper.cpp"
    info "Setting up whisper.cpp (model: $WHISPER_MODEL_NAME) in $wdir..."
    if [[ ! -d "$wdir/.git" ]]; then
        run git clone --depth 1 "$WHISPER_REPO" "$wdir"
    fi
    if [[ ! -x "$wdir/build/bin/whisper-cli" ]]; then
        local jobs
        jobs=$(nproc 2>/dev/null || echo 4)
        run cmake -S "$wdir" -B "$wdir/build" -DCMAKE_BUILD_TYPE=Release
        run cmake --build "$wdir/build" -j "$jobs" --target whisper-cli
    fi
    if [[ ! -f "$wdir/models/ggml-${WHISPER_MODEL_NAME}.bin" ]]; then
        run bash "$wdir/models/download-ggml-model.sh" "$WHISPER_MODEL_NAME"
    fi
    if [[ ! -f "$wdir/models/ggml-silero-v6.2.0.bin" && -f "$wdir/models/download-vad-model.sh" ]]; then
        run bash "$wdir/models/download-vad-model.sh" silero-v6.2.0 || warn "Silero VAD download failed (optional)"
    fi
    ok "whisper.cpp ready"
}

install_tts() {
    [[ $DO_TTS -eq 1 ]] || { info "Skipping Kokoro-82M TTS (--no-tts)"; return 0; }
    local venv="$DATA_DIR/venv"
    local mdir="$DATA_DIR/models"
    info "Setting up Kokoro-82M ONNX TTS in $venv..."
    run mkdir -p "$mdir"
    if [[ ! -x "$venv/bin/python" ]]; then
        if command -v uv >/dev/null 2>&1; then
            run uv venv "$venv" --python 3.12
            run uv pip install --python "$venv/bin/python" kokoro-onnx soundfile numpy pillow
        else
            run python3 -m venv "$venv"
            run "$venv/bin/pip" install --upgrade pip
            run "$venv/bin/pip" install kokoro-onnx soundfile numpy pillow
        fi
    fi
    # Explanation Mode renders its drawings with Pillow inside this venv, and a
    # venv created by an older install may not have it yet.
    if ! "$venv/bin/python" -c "import PIL" >/dev/null 2>&1; then
        if command -v uv >/dev/null 2>&1; then
            run uv pip install --python "$venv/bin/python" pillow
        else
            run "$venv/bin/pip" install pillow
        fi
    fi
    if [[ ! -f "$mdir/kokoro-v1.0.onnx" ]]; then
        run curl -fL "$KOKORO_MODEL_URL" -o "$mdir/kokoro-v1.0.onnx"
    fi
    if [[ ! -f "$mdir/voices-v1.0.bin" ]]; then
        run curl -fL "$KOKORO_VOICES_URL" -o "$mdir/voices-v1.0.bin"
    fi
    ok "Kokoro-82M TTS ready"
}

install_avatar() {
    [[ $DO_AVATAR -eq 1 ]] || { info "Skipping avatar & speech bubble (--no-avatar)"; return 0; }
    info "Building Wayland speech bubble (t3-chan-bubble)..."
    run make -C "$REPO_DIR/bubble" clean
    run make -C "$REPO_DIR/bubble"
    run install -Dm755 "$REPO_DIR/bubble/t3-chan-bubble" "$BIN_DIR/t3-chan-bubble"
    run make -C "$REPO_DIR/bubble" clean
    [[ $COMPAT_SYMLINKS -eq 1 ]] && run ln -sf "$BIN_DIR/t3-chan-bubble" "$BIN_DIR/t3-voice-bubble"
    ok "t3-chan-bubble installed"

    if [[ $DO_CONTROL -eq 1 && -d "$REPO_DIR/draw" ]]; then
        info "Building Wayland screen draw overlay (t3-chan-draw)..."
        run make -C "$REPO_DIR/draw" clean
        run make -C "$REPO_DIR/draw"
        run install -Dm755 "$REPO_DIR/draw/t3-chan-draw" "$BIN_DIR/t3-chan-draw"
        run make -C "$REPO_DIR/draw" clean
        ok "t3-chan-draw installed"
    fi

    if [[ $ACCEPT_LIVE2D_EULA -ne 1 ]]; then
        if [[ $NON_INTERACTIVE -eq 1 ]]; then
            warn "Skipping Waifuland Live2D download in --yes mode without --accept-live2d-eula."
            warn "Re-run with --accept-live2d-eula after reviewing Live2D Cubism SDK license terms."
            return 0
        fi
        printf '\nWaifuland requires downloading the Live2D Cubism SDK for Native (proprietary Core library)\n'
        printf 'and sample models under Live2D Inc. license terms.\n'
        printf 'Proceed with downloading & building Waifuland? [y/N] '
        read -r ans || ans="n"
        if [[ ${ans,,} != "y" && ${ans,,} != "yes" ]]; then
            info "Skipping Waifuland."
            if [[ $DRY_RUN -eq 0 && -f "$CONFIG_DIR/config" ]]; then
                sed -i "s|^AVATAR_ENABLED=.*|AVATAR_ENABLED=0|" "$CONFIG_DIR/config"
            fi
            return 0
        fi
    fi

    local wfdir="$DATA_DIR/waifuland"
    info "Setting up Waifuland ($WAIFULAND_BRANCH) in $wfdir..."
    if [[ ! -d "$wfdir/.git" ]]; then
        run git clone -b "$WAIFULAND_BRANCH" "$WAIFULAND_REPO" "$wfdir"
        run git -C "$wfdir" checkout "$WAIFULAND_COMMIT" || true
    fi
    if [[ -x "$REPO_DIR/waifuland-overlay/apply.sh" ]]; then
        run bash "$REPO_DIR/waifuland-overlay/apply.sh" "$wfdir"
    fi
    if [[ ! -x "$wfdir/build/bin/waifuland" ]]; then
        run bash -c "cd '$wfdir' && ./install.sh"
    fi
    run ln -sf "$wfdir/build/bin/waifuland" "$BIN_DIR/waifuland"
    [[ -x "$wfdir/waifuland-ctl" ]] && run ln -sf "$wfdir/waifuland-ctl" "$BIN_DIR/waifuland-ctl"

    local wfcfg="${XDG_CONFIG_HOME:-$HOME/.config}/waifuland"
    run mkdir -p "$wfcfg/models"
    if [[ ! -f "$wfcfg/config.json" ]]; then
        run install -Dm644 "$REPO_DIR/config/waifuland.config.example.json" "$wfcfg/config.json"
    fi
    if [[ $DRY_RUN -eq 0 ]]; then
        local sample_root
        sample_root=$(find "$wfdir" -maxdepth 3 -type d -name Resources 2>/dev/null | head -n 1 || true)
        if [[ -n $sample_root ]]; then
            for m in Mao Hiyori Haru Rice; do
                if [[ -d "$sample_root/$m" && ! -d "$wfcfg/models/$m" ]]; then
                    cp -r "$sample_root/$m" "$wfcfg/models/$m"
                fi
            done
        fi
    fi
    ok "Waifuland ready"
}

install_unit() {
    local name="$1"
    local dst="$SYSTEMD_DIR/$name"
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '[dry-run] install unit %s -> %s (BIN_DIR=%s)\n' "$name" "$dst" "$BIN_DIR"
    else
        sed "s|%h/.local/bin|$BIN_DIR|g" "$REPO_DIR/systemd/$name" >"$dst"
        chmod 644 "$dst"
    fi
}

install_systemd() {
    [[ $DO_SYSTEMD -eq 1 ]] || { info "Skipping systemd units (--no-systemd)"; return 0; }
    command -v systemctl >/dev/null 2>&1 || { warn "systemctl not found; skipping systemd user services"; return 0; }
    info "Installing systemd user services to $SYSTEMD_DIR..."
    run mkdir -p "$SYSTEMD_DIR"
    install_unit t3-chan-ptt.service
    if [[ $DO_CONTROL -eq 1 ]]; then
        install_unit t3-chan-control.service
    fi
    if [[ $DO_AVATAR -eq 1 ]]; then
        install_unit t3-chan-bubble.service
        if [[ $DO_CONTROL -eq 1 && -f "$REPO_DIR/systemd/t3-chan-draw.service" ]]; then
            install_unit t3-chan-draw.service
        fi
        if [[ -x "$BIN_DIR/waifuland" || $DRY_RUN -eq 1 ]]; then
            install_unit waifuland.service
        fi
    fi
    run systemctl --user daemon-reload || true
    run systemctl --user enable --now t3-chan-ptt.service || warn "Could not start t3-chan-ptt.service now"
    if [[ $DO_CONTROL -eq 1 ]]; then
        run systemctl --user enable --now t3-chan-control.service || warn "Could not start t3-chan-control.service now"
    fi
    if [[ $DO_AVATAR -eq 1 ]]; then
        run systemctl --user enable --now t3-chan-bubble.service || true
        [[ -x "$BIN_DIR/waifuland" ]] && { run systemctl --user enable --now waifuland.service || true; }
    fi
    ok "systemd user services configured"
}

check_post_install() {
    if ! id -nG 2>/dev/null | tr ' ' '\n' | grep -qx input; then
        warn "Your user '$USER' is NOT in the 'input' group (required for push-to-talk)."
        warn "Run:  sudo usermod -aG input \"\$USER\"   then log out and log back in."
    fi
    if [[ ":$PATH:" != *":$BIN_DIR:"* ]]; then
        warn "$BIN_DIR is not in your PATH. Add:  export PATH=\"$BIN_DIR:\$PATH\""
    fi
    echo ""
    ok "t3-chan installation complete!"
    echo "Next steps:"
    echo "  1. Run:  t3-chan-doctor        (verify every dependency)"
    echo "  2. Run:  t3-chan probe         (pick your mouse/keyboard push-to-talk button)"
    echo "  3. Run:  t3-chan status        (check active thread and daemon status)"
}

install_system_deps
install_core_bins
install_whisper
install_tts
install_avatar
install_systemd
check_post_install
