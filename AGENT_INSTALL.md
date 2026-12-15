# AI Agent Installation Runbook (`t3-chan`)

This document is written specifically for **AI coding agents** (T3 Code, Claude Code, Codex, OpenCode, Cursor, etc.) asked by a user to install and configure `t3-chan` on a Linux machine.

Follow these steps in order. Do not skip verification.

---

## Step 1: Inspect the Host Environment

Run this single read-only probe first:

```bash
cat /etc/os-release | grep -E '^(ID|ID_LIKE|PRETTY_NAME)='
echo "SESSION=$XDG_SESSION_TYPE DESKTOP=$XDG_CURRENT_DESKTOP WAYLAND=$WAYLAND_DISPLAY"
id -nG
command -v t3 || ls -la "$HOME/.t3/bin/t3" 2>/dev/null || echo "T3_MISSING"
command -v pw-record pw-play ffmpeg ffprobe python3 git cmake gcc || true
```

Decision rules:
1. **Compositor check**:
   - `niri`, `hyprland`, `sway`, `river`, `wayfire`, or `kde` (Wayland): supports `wlr-layer-shell` → full install (voice + speech bubble + optional Waifuland Live2D avatar).
   - `gnome`, `x11`, or headless: does **not** support `wlr-layer-shell` → pass `--no-avatar` (voice-only mode works great).
2. **Live2D EULA check**:
   - Waifuland downloads the proprietary **Live2D Cubism SDK Core** and sample models from Live2D Inc.
   - **Ask the user once** before passing `--accept-live2d-eula`. If the user wants voice-only or declines, pass `--no-avatar` (or omit `--accept-live2d-eula` so only `t3-chan-bubble` is built).
3. **T3 Code CLI check**:
   - `t3-chan` needs the `t3` CLI (`~/.t3/bin/t3` or on `PATH`). If missing, inform the user to install/enable T3 Code CLI first, or set `T3CODE_CLI_PATH` in `~/.config/t3-chan/config`.

---

## Step 2: Distro Package Matrix

`./install.sh` automatically installs packages on Arch, Debian/Ubuntu, Fedora, and openSUSE. If running with `--no-system-deps` or on NixOS, use the matching list below:

### Arch / CachyOS / Manjaro / EndeavourOS
```bash
sudo pacman -S --needed --noconfirm \
  git curl unzip cmake base-devel pkgconf python python-evdev python-pillow \
  pipewire ffmpeg libnotify \
  wayland wayland-protocols cairo pango libglvnd mesa
```

### Debian / Ubuntu / Pop!_OS / Linux Mint
```bash
sudo apt-get update && sudo apt-get install -y \
  git curl unzip cmake build-essential pkg-config python3 python3-venv python3-pip \
  python3-evdev python3-pil pipewire-bin ffmpeg libnotify-bin \
  libwayland-dev wayland-protocols libcairo2-dev libpango1.0-dev \
  libegl1-mesa-dev libgles2-mesa-dev libgl1-mesa-dev
```

### Fedora / Nobara / RHEL
```bash
sudo dnf install -y \
  git curl unzip cmake gcc gcc-c++ make pkgconf-pkg-config python3 \
  python3-evdev python3-pillow pipewire-utils ffmpeg libnotify \
  wayland-devel wayland-protocols-devel cairo-devel pango-devel \
  mesa-libEGL-devel mesa-libGL-devel
```

### openSUSE Tumbleweed / Leap
```bash
sudo zypper --non-interactive install \
  git curl unzip cmake gcc gcc-c++ make pkg-config python3 \
  python3-evdev python3-Pillow pipewire-tools ffmpeg libnotify-tools \
  wayland-devel wayland-protocols-devel cairo-devel pango-devel \
  Mesa-libEGL-devel Mesa-libGL-devel
```

### NixOS
Add the following packages to `environment.systemPackages` / `home.packages` (or `nix-shell -p`), then run `./install.sh --yes --no-system-deps`:
```nix
git curl unzip cmake gcc gnumake pkg-config python3
python3Packages.evdev python3Packages.pillow
pipewire ffmpeg libnotify
wayland wayland-protocols wayland-scanner cairo pango libGL mesa
```

---

## Step 3: Run the Installer

Clone the repository and run `./install.sh` non-interactively:

```bash
git clone https://github.com/Sofus633/t3-chan.git
cd t3-chan

# Option A: Full install with Live2D avatar (only after user approves Live2D SDK terms)
./install.sh --yes --accept-live2d-eula

# Option B: Voice + Wayland speech bubble (no proprietary Live2D download)
./install.sh --yes

# Option C: Voice-only (GNOME, X11, or headless)
./install.sh --yes --no-avatar
```

Optional flags:
- `--whisper-model base` (faster/smaller on low-CPU machines; default `small`)
- `--no-control` (skip Pilot `/dev/uinput` desktop control binary, Python deps, and `t3-chan-control.service`)
- `--compat-t3-voice` (also creates `t3-voice*` symlinks for legacy scripts)
- `--dry-run` (verify exact commands first)

---

## Step 4: Input Group & `/dev/uinput` Permissions (Required for Push-to-Talk & Desktop Control)

If `id -nG` does **not** include `input`:

```bash
sudo usermod -aG input "$USER"
```

For Pilot desktop control (`t3-chan-control`), `/dev/uinput` must also be writable by your user. If `test -w /dev/uinput` fails on your distro, install a udev rule:

```bash
echo 'KERNEL=="uinput", GROUP="input", MODE="0660", OPTIONS+="static_node=uinput"' | sudo tee /etc/udev/rules.d/99-t3-chan-uinput.rules
sudo udevadm control --reload-rules && sudo udevadm trigger /dev/uinput
```

Tell the user they must **log out and log back in** (or reboot) once for the new group membership to take effect on `/dev/input/event*` and `/dev/uinput`.

---

## Step 5: Configure Compositor & Default Project

1. Set the user's preferred default T3 project in `~/.config/t3-chan/config`:
   ```bash
   sed -i "s|^T3_PROJECT=.*|T3_PROJECT=\"$PWD\"|" "${XDG_CONFIG_HOME:-$HOME/.config}/t3-chan/config"
   ```
2. If the user is on **Niri**, **Hyprland**, or **Sway** and plans to use a mouse thumb button (`BTN_SIDE` / `BTN_EXTRA`) for push-to-talk, offer to add the button-swallow snippet from [docs/COMPOSITORS.md](docs/COMPOSITORS.md) so browsers don't navigate Back/Forward when holding PTT.

---

## Step 6: Verify the Installation

Run all verification checks:

```bash
t3-chan-doctor
t3-chan --version
t3-chan status
t3-chan control status
t3-chan control benchmark --dry-run
t3-chan say "T3 chan is installed and ready."
```

Expected results:
- `t3-chan-doctor` exits `0` with `0 failures`.
- `t3-chan control status` prints monitor geometry and daemon status (and `t3-chan control screenshot` captures the focused monitor).
- `t3-chan say ...` plays audible speech through PipeWire (and shows the avatar + speech bubble if enabled).
- Vision backends for `t3-chan control run` can be configured in `~/.config/t3-chan/config` (`T3_CHAN_VISION_BACKEND`: `auto`, `local`, `http`, `ollama`, `stream`, or `t3`; `T3_CHAN_VISION_URL`, `T3_CHAN_VISION_MODEL`).
- Accessibility Type-to-Talk can be bound via `t3-chan probe --type` or `TYPE_COMBO="super+shift+t"` in `~/.config/t3-chan/config` (or by binding `t3-chan type` in the compositor).
- Finally, tell the user to run `t3-chan probe` in their terminal and press their desired push-to-talk mouse button or key, then restart the daemon with:
  ```bash
  systemctl --user restart t3-chan-ptt
  ```

---

## Troubleshooting Decision Tree

| Symptom | Cause | Fix |
|---|---|---|
| `No readable /dev/input/event* devices` | User not in `input` group yet | `sudo usermod -aG input "$USER"` + re-login |
| `pw-record: command not found` | PipeWire CLI tools missing | Install `pipewire` / `pipewire-bin` / `pipewire-utils` |
| `t3-chan-bubble` says `Missing required Wayland globals` | Compositor lacks `wlr-layer-shell` (e.g. GNOME/X11) | Set `AVATAR_ENABLED=0` and `BUBBLE_ENABLED=0` in `~/.config/t3-chan/config` |
| `whisper-cli not found` | Build failed or custom path | Run `./install.sh --no-system-deps --no-tts --no-avatar` or set `WHISPER_CLI=/path/to/whisper-cli` |
| Wrong mouse button triggers PTT | Default `PTT_KEYCODE=275` doesn't match user's mouse | Run `t3-chan probe` and `systemctl --user restart t3-chan-ptt` |
| `/dev/uinput is not writable` | Missing `input` group or udev rule for `uinput` | Add udev rule from Step 4, ensure user is in `input` group, re-login |
| `Missing python-evdev or python-pillow` | Control Python packages not installed | Install `python-evdev python-pillow` (Arch) / `python3-evdev python3-pil` (Debian/Ubuntu) / `python3-evdev python3-pillow` (Fedora) / `python3-evdev python3-Pillow` (openSUSE) |
| Browser goes Back when holding mouse thumb button | Compositor forwards mouse side button | Add button-swallow rule from `docs/COMPOSITORS.md` |
