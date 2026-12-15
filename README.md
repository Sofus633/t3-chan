# t3-chan

> [!NOTE]
> This project has not been human-tested end-to-end yet. Early testers are very welcome to try it out and open an issue or pull request at https://github.com/Sofus633/t3-chan/issues to report bugs or request fixes.

**Local voice assistant, push-to-talk daemon, neural TTS, Wayland speech bubble, Live2D anime avatar, and Skydive-style ultra-low-latency desktop control bridge for [T3 Code](https://t3.codes) on Linux.**

Hold a mouse button (or key), speak naturally in English or French, and `t3-chan` transcribes locally with **whisper.cpp**, routes your request into your active **T3 Code** thread (or spawns nested sub-agents / autonomous desktop control), and speaks the reply locally using **Kokoro-82M ONNX** with real-time 30 fps Live2D lip-sync and word-synced Wayland captions.

---

## Install with an AI Agent (Fastest)

Using T3 Code, Claude Code, Codex, or another AI coding agent? Just paste this into your agent:

> Clone `https://github.com/Sofus633/t3-chan` and follow `AGENT_INSTALL.md` to install and verify `t3-chan` on my Linux machine.

`AGENT_INSTALL.md` contains deterministic, non-interactive commands for **Arch / CachyOS / Manjaro**, **Debian / Ubuntu**, **Fedora**, **openSUSE**, and **NixOS**, plus compositor-specific setup for **Niri**, **Hyprland**, **Sway**, **KDE Wayland**, **GNOME**, and **X11**.

---

## Quick Install (Humans)

```bash
git clone https://github.com/Sofus633/t3-chan.git
cd t3-chan
./install.sh
```

Common flags:

```bash
# Voice-only mode (no Live2D avatar or Wayland speech bubble — works on GNOME / X11 too)
./install.sh --no-avatar

# Skip Skydive desktop control (mouse/keyboard/vision daemon)
./install.sh --no-control

# Non-interactive full install (includes Waifuland Live2D after reviewing Live2D SDK terms)
./install.sh --yes --accept-live2d-eula

# Preview every command before changing anything
./install.sh --dry-run

# Pick a smaller/faster Whisper model (tiny, base, small, medium, large-v3-turbo)
./install.sh --whisper-model base

# Cleanly remove installed binaries & systemd user services
./install.sh --uninstall
```

After installing:

```bash
# 1. Verify all dependencies and permissions
t3-chan-doctor

# 2. Pick your push-to-talk mouse button or key interactively
t3-chan probe

# 3. Check status
t3-chan status
```

> **Permissions note:** Raw push-to-talk reads `/dev/input/event*`. If `t3-chan-doctor` reports you are not in the `input` group, run:
> ```bash
> sudo usermod -aG input "$USER"
> ```
> Then log out and log back in once.

---

## Architecture

| Component | Location | Role |
|---|---|---|
| `t3-chan` | `bin/t3-chan` | Main CLI orchestrator: PipeWire capture, whisper.cpp STT, voice command routing (`new`, `subagent`, `queue`), T3 CLI bridge, instant acks, avatar & bubble IPC |
| `t3-chan-ptt` | `bin/t3-chan-ptt` | Low-level Linux `evdev` push-to-talk daemon with micro-switch release debounce & interactive `--probe` |
| `t3-chan-tts` | `bin/t3-chan-tts` | Local Kokoro-82M ONNX neural TTS, sentence pipelining, `pw-play` audio, 30 fps Waifuland lip-sync, word-synced captions |
| `t3-chan-bubble` | `bubble/t3-chan-bubble.c` | Native C Wayland (`wlr-layer-shell` + Cairo/Pango) speech bubble that follows your Live2D character at 20 Hz while visible and sleeps at 0% CPU when hidden |
| `t3-chan-control` | `bin/t3-chan-control` + `control/` | **v2.0 Skydive-style desktop control**: persistent hot `/dev/uinput` daemon (zero spawn overhead), multi-monitor Wayland coordinate mapping, instant physical human-takeover & `ESC` panic abort, fast screen capture, and Observe→Plan→Act vision loop |
| `Waifuland` | Installed to `~/.local/share/t3-chan/waifuland` | Optional Live2D Cubism Wayland overlay (`wlr-layer-shell` + EGL) with auto-hide (0% idle GPU overhead) |

---

## Everyday CLI Commands

```bash
t3-chan status                       # Active T3 thread, daemon state, config summary
t3-chan probe                        # Interactively bind a mouse button or key for PTT
t3-chan send "Summarize git status"  # Send text directly through the voice pipeline
t3-chan subagent "Audit tests"       # Run a nested sub-agent inside the active T3 chat
t3-chan new [project] [message]      # Start a fresh T3 conversation
t3-chan set <thread_id>              # Attach voice to an existing T3 thread
t3-chan say "Hello from Kokoro!"     # Test local neural TTS directly
t3-chan voice list                   # List built-in anime presets and Kokoro voices
t3-chan voice set anime_soft         # Change TTS voice (supports weighted blends: a:0.6+b:0.4)
t3-chan voice pick                   # Interactive fzf/menu voice picker with live preview
t3-chan avatar show|hide|auto-hide|always-on|model <name>
t3-chan stop-tts                     # Immediately stop current speech
```

### Spoken Voice Commands (English & French)

Start a voice recording with any of these prefixes:
- **"New session ..."** / **"Nouvelle session ..."** — opens a fresh T3 Code conversation.
- **"Sub-agent ..."** / **"Sous-agent ..."** — delegates the request to a nested sub-agent inside the current chat.
- **"Queue ..."** / **"En file ..."** — queues the message directly onto the active thread.
- **"Skydive ..."** / **"Desktop control ..."** / **"Control desktop ..."** / **"Control my screen ..."** — runs the Skydive autonomous desktop control loop for your spoken goal.
- **"Stop control"** / **"Stop moving"** / **"Hands off"** / **"Arrête le contrôle"** — immediately aborts active desktop control and releases all virtual keys/buttons.

---

## v2.0 Skydive-Style Desktop Control

`t3-chan control` brings sub-millisecond Linux desktop automation inspired by real-time vision-action loops:

- **Zero-spawn-overhead `/dev/uinput` daemon** (`t3-chan-control.service`): keeps a persistent virtual absolute tablet + relative mouse + keyboard open over a Unix socket (`$XDG_RUNTIME_DIR/t3-chan-control.sock`).
- **Multi-monitor Wayland & X11 coordinate mapping**: queries Niri, Hyprland, Sway, or `xrandr` to map `focused`, `norm1000` (`0..1000`), `norm1` (`0..1`), and `global` coordinates accurately even with negative-offset multi-monitor layouts.
- **Instant physical human-takeover & `ESC` panic abort**: monitors physical `/dev/input/event*` devices (ignoring its own virtual `t3-chan-uinput-*` devices). Moving your real mouse, clicking, or pressing `ESC` aborts any running batch in `<1ms` and releases all held keys/buttons.
- **Pluggable vision backends**: `openai` (OpenAI or any OpenAI-compatible local server like Ollama / llama-server / vLLM via `T3_CHAN_VISION_URL`), `gemini` (`GEMINI_API_KEY`), `t3` (local T3 Code CLI bridge — zero extra API keys), and `mock` (offline deterministic testing).
- **Distro packages** (installed automatically by `./install.sh`): Arch `python-evdev python-pillow`, Debian/Ubuntu `python3-evdev python3-pil`, Fedora `python3-evdev python3-pillow`, openSUSE `python3-evdev python3-Pillow`.

### Desktop Control CLI Examples

```bash
t3-chan control status                                   # Daemon status, monitor geometry, focused window
t3-chan control move 500 500 --space norm1000 --smooth   # Smooth cubic ease-out move to monitor center
t3-chan control click 500 320 --space norm1000           # Click at normalized coordinates
t3-chan control drag 200 200 600 400 --space norm1000    # Smooth drag
t3-chan control scroll -3                                # Scroll down 3 notches
t3-chan control type "hello world"                       # Type text via virtual keyboard (wtype fallback for Unicode)
t3-chan control key ctrl+l                               # Press a key combo
t3-chan control screenshot --grid --out /tmp/screen.jpg  # Capture focused monitor with 0..1000 grid & latency stats
t3-chan control run "Open settings and enable dark mode" # Run autonomous Observe->Plan->Act loop
t3-chan control stop                                     # Immediately abort control & release all keys/buttons
t3-chan control benchmark --iterations 50                # Measure raw input dispatch latency
```

---

## Configuration

All settings live in `${XDG_CONFIG_HOME:-$HOME/.config}/t3-chan/config` (copied from [config/config.example](config/config.example)).

- **Compositor keybind tips** (swallowing mouse thumb buttons so browsers don't navigate Back/Forward): see [docs/COMPOSITORS.md](docs/COMPOSITORS.md).
- **AI-agent install guide**: see [AGENT_INSTALL.md](AGENT_INSTALL.md).

---

## Third-Party Licenses

`t3-chan` itself is MIT licensed (see [LICENSE](LICENSE)). Third-party models and binaries (`whisper.cpp`, `kokoro-onnx` / Kokoro-82M, `Waifuland`, and the proprietary Live2D Cubism SDK Core & sample models) are **not** vendored in this repository and are downloaded at install time under their respective licenses.
