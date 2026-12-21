# t3-chan

**Local voice assistant for [T3 Code](https://t3.codes) on Linux**: push-to-talk, on-device STT/TTS, Wayland speech bubbles, optional Live2D avatar, and Pilot desktop control.

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Linux-brightgreen.svg)](#install)
[![Version](https://img.shields.io/badge/version-2.0.0-informational.svg)](bin/t3-chan)
[![Wayland](https://img.shields.io/badge/Wayland-wlr--layer--shell-purple.svg)](docs/COMPOSITORS.md)
[![STT](https://img.shields.io/badge/STT-whisper.cpp-orange.svg)](#architecture)
[![TTS](https://img.shields.io/badge/TTS-Kokoro--82M%20ONNX-ff69b4.svg)](#architecture)
[![Issues](https://img.shields.io/github/issues/Sofus633/t3-chan)](https://github.com/Sofus633/t3-chan/issues)

> [!NOTE]
> This project has not been human-tested end-to-end yet. Early testers are welcome: [open an issue](https://github.com/Sofus633/t3-chan/issues) or a PR if something breaks.

Hold a mouse button (or key), speak in English or French, and `t3-chan` transcribes locally with **whisper.cpp**, sends the request to your active **T3 Code** thread (or a nested sub-agent / Pilot desktop control goal), then speaks the reply with **Kokoro-82M ONNX**, with word-synced Wayland captions and optional 30 fps Live2D lip-sync.

<p align="center">
  <img src="docs/screenshots/persona-hero.jpg" alt="Mao, the default Live2D persona, with the speech bubble" width="720" /><br/>
  <em>Mao, the default Live2D persona</em>
</p>

<p align="center">
  <img src="docs/media/persona-demo.gif" alt="Demo: Mao listening, then talking with lip-sync and animations while the speech bubble shows the reply" width="500" /><br/>
  <em>Mao listening and answering, with lip-sync, animations and the speech bubble. <a href="docs/media/persona-demo.mp4">Watch the MP4 with sound</a></em>
</p>

- [Features](#features)
- [Demo](#demo)
- [Screenshots](#screenshots)
- [Install](#install)
- [Usage](#usage)
- [Configuration](#configuration)
- [Benchmarks](#benchmarks)
- [License](#license)

---

## Features

- **Push-to-talk daemon** (`t3-chan-ptt`): Linux `evdev` capture with release debounce and interactive `t3-chan probe`
- **Local STT**: whisper.cpp (`pw-record` → WAV → `whisper-cli`), language auto-detect (EN/FR and more)
- **Local neural TTS**: Kokoro-82M ONNX presets (`anime`, `anime_kawaii`, `anime_bright`, `anime_soft`, `anime_fr`) plus blendable Kokoro voices
- **Wayland speech bubble**: native C `wlr-layer-shell` overlay with listening / user / bot captions
- **Optional Live2D avatar**: Waifuland Cubism overlay with lip-sync and auto-hide (0% idle GPU when hidden)
- **T3 Code bridge**: send / queue / nested sub-agent / new session voice commands
- **Accessibility Type-to-Talk** (`t3-chan type`): press a global keybind (via `t3-chan probe --type` or your compositor) to open a quick typing overlay (`fuzzel` / `wofi` / `rofi` / `zenity` / GTK) with phrase history and `say:` AAC speak-aloud support — full feature parity without a microphone
- **Pilot desktop control**: persistent `/dev/uinput` daemon, multi-monitor mapping, physical takeover + `ESC` panic, Excalidraw-style on-screen draw overlay (`t3-chan-draw`), and local-first / streaming vision Observe→Plan→Act loop
- **Explanation Mode** (`t3-chan explain`): synchronized step-by-step Kokoro TTS narration paired with detached floating basic shapes (lines, arrows, circles, outline rects—never UI scenes or text cards). See [docs/EXPLANATION_MODE.md](docs/EXPLANATION_MODE.md).
- **One-shot installer**: Arch, Debian/Ubuntu, Fedora, openSUSE, NixOS; compositor tips for Niri, Hyprland, Sway, KDE, GNOME, X11

### Spoken voice prefixes

| English | French | Action |
|---|---|---|
| `New session …` | `Nouvelle session …` | Fresh T3 conversation (otherwise stays in the same session and lets the agent decide) |
| `Sub-agent …` | `Sous-agent …` | Nested sub-agent in the active session (or immediate parallel task if busy, never queued) |
| `Queue …` | `En file …` | Explicit opt-in queue onto the active thread (busy turns run in parallel by default) |
| `Pilot …` / `Desktop control …` | n/a | Autonomous desktop control loop |
| `Stop control` / `Hands off` | `Arrête le contrôle` | Abort control & release keys |
| `Explanation mode …` / `Explain on screen …` | `Mode explication …` / `Explique sur l'écran …` | Synchronized spoken + detached basic-shape explanation sequence |
| `Clear drawings` / `Clear the screen` | `Efface le dessin` / `Efface l'écran` | Clear on-screen explanation shapes immediately |

---

## Demo

The clip at the top shows Mao, the default Live2D persona, going through a voice turn: idle, listening, the user's question in the bubble, then the spoken reply with lip-sync, gestures and word-by-word captions. [MP4 with sound](docs/media/persona-demo.mp4).

### Voice samples

Kokoro-82M ONNX samples generated with `t3-chan-tts`. GitHub doesn't play audio inline in Markdown, so open the files to listen:

| Voice preset | Text | File |
|---|---|---|
| `anime` | Hi! I'm t3-chan, your local voice assistant for T3 Code. | [anime_hello.ogg](docs/audio/anime_hello.ogg) |
| `anime_kawaii` | Got it! Running that for you now. | [kawaii_ack.ogg](docs/audio/kawaii_ack.ogg) |
| `anime_soft` | Done. The patch is ready to review. | [soft_done.ogg](docs/audio/soft_done.ogg) |
| `anime_fr` | Bonjour ! Je suis prête à t'aider. | [fr_bonjour.ogg](docs/audio/fr_bonjour.ogg) |

Audio players are also available on the [project website](https://sofus633.github.io/t3-chan/).

---

## Screenshots

<p align="center">
  <img src="docs/screenshots/persona-closeup.jpg" alt="Mao, close-up" width="280" /><br/>
  <em>Mao, close-up</em>
</p>

| Speech bubble | Listening | Pilot coordinate grid |
|:---:|:---:|:---:|
| ![Speech bubble](docs/screenshots/speech-bubble.png) | ![Listening](docs/screenshots/listening.png) | ![Control grid](docs/screenshots/control-grid.jpg) |

<p align="center">
  <img src="docs/screenshots/help.png" alt="t3-chan --help" width="640" /><br/>
  <em><code>t3-chan --help</code></em>
</p>

<p align="center">
  <img src="docs/screenshots/status.png" alt="t3-chan status" width="560" />
  <img src="docs/screenshots/doctor.png" alt="t3-chan-doctor" width="560" /><br/>
  <em><code>t3-chan status</code> · <code>t3-chan-doctor</code></em>
</p>

<p align="center">
  <img src="docs/screenshots/voice-list.png" alt="t3-chan voice list" width="640" /><br/>
  <em><code>t3-chan voice list</code>: anime presets and Kokoro voices</em>
</p>

<p align="center">
  <img src="docs/screenshots/tts-say.png" alt="t3-chan say TTS" width="640" /><br/>
  <img src="docs/screenshots/tts-waveform.png" alt="Kokoro TTS waveform" width="640" /><br/>
  <em>Kokoro-82M ONNX speech output (<code>t3-chan say</code>)</em>
</p>

<p align="center">
  <img src="docs/screenshots/control.png" alt="Pilot control status and benchmark" width="560" /><br/>
  <em>Pilot <code>status</code> and dry-run <code>benchmark</code></em>
</p>

<p align="center">
  <img src="docs/screenshots/install.png" alt="install.sh dry-run" width="640" /><br/>
  <em><code>./install.sh --dry-run</code></em>
</p>

---

## Install

```bash
git clone https://github.com/Sofus633/t3-chan.git
cd t3-chan
./install.sh
```

Useful flags:

```bash
./install.sh --no-avatar                 # voice-only (GNOME / X11 friendly)
./install.sh --no-control                # skip Pilot desktop control
./install.sh --yes --accept-live2d-eula  # non-interactive + Live2D after reviewing SDK terms
./install.sh --dry-run                   # print commands only
./install.sh --whisper-model base        # tiny | base | small | medium | large-v3-turbo
./install.sh --uninstall
```

After install:

```bash
t3-chan-doctor   # verify deps & permissions
t3-chan probe    # bind PTT mouse button / key
t3-chan status
```

> **Permissions:** PTT reads `/dev/input/event*`. If doctor says you are not in the `input` group:
> ```bash
> sudo usermod -aG input "$USER"
> ```
> Then log out and back in.

### Install with an AI agent

Paste this into T3 Code, Claude Code, Codex, Cursor, etc.:

> Clone `https://github.com/Sofus633/t3-chan` and follow `AGENT_INSTALL.md` to install and verify `t3-chan` on my Linux machine.

`AGENT_INSTALL.md` has non-interactive steps for **Arch / CachyOS / Manjaro**, **Debian / Ubuntu**, **Fedora**, **openSUSE**, and **NixOS**, plus compositor setup for **Niri**, **Hyprland**, **Sway**, **KDE Wayland**, **GNOME**, and **X11**.

---

## Usage

```bash
t3-chan status
t3-chan probe [--type]
t3-chan type [--speak-only]
t3-chan send "Summarize git status"
t3-chan subagent "Audit tests"
t3-chan new [project] [message]
t3-chan set <thread_id>
t3-chan say "Hello from Kokoro!"
t3-chan voice list | set | pick
t3-chan avatar show|hide|auto-hide|always-on|model <name>
t3-chan control status|move|click|draw|run|stop|benchmark|…
t3-chan explain --json '<json>' | --file <path> | --stdin | clear | "<topic>"
t3-chan stop-tts
```

### Accessibility (Type-to-Talk)

For users who cannot speak, don't have a microphone, or are in a quiet environment:

```bash
t3-chan probe --type                   # bind a global key / combo (e.g. Super+Shift+T or F9)
t3-chan type                           # open the on-screen typing prompt directly
t3-chan type --speak-only              # AAC mode: speak typed text aloud via Kokoro TTS
```

Prefixing any typed message with `say: ...` or `speak: ...` speaks it aloud immediately; all voice prefixes (`New session`, `Sub-agent`, `Queue`, `Pilot`, `Stop control`) work identically when typed. You can also bind `t3-chan type` in your compositor (see [docs/COMPOSITORS.md](docs/COMPOSITORS.md)).

### Pilot desktop control

```bash
t3-chan control status
t3-chan control move 500 500 --space norm1000 --smooth
t3-chan control click 500 320 --space norm1000
t3-chan control draw curved-arrow 250 200 500 320 --color rose --label "Click here" --panel
t3-chan control draw image /path/to/diagram.png 650 120 --w 280
t3-chan control draw clear
t3-chan control screenshot --grid --out /tmp/screen.jpg
t3-chan control run "Open settings and enable dark mode"
t3-chan control stop
t3-chan control benchmark --mode input --iterations 50   # input tool dispatch only (excludes LLM thinking)
t3-chan control benchmark --mode capture                 # capture width/quality/PSNR sweep
t3-chan control benchmark --mode vision                  # single-shot vs stream ring-buffer + backend probes
```

Vision backends for `control run` (local-first, external-capable): `auto` (detects local Ollama / llama-server / vLLM first, then `T3_CHAN_VISION_URL`, then `t3`), `local`, `http` (any local or external chat-completions URL via `T3_CHAN_VISION_URL`), `ollama` (native `/api/chat`), `stream` (live background frame ring-buffer / video clip for video-capable vision models), and `t3` (global T3 Code CLI with warm thread reuse).

---

## Configuration

Settings live in `${XDG_CONFIG_HOME:-$HOME/.config}/t3-chan/config` (from [config/config.example](config/config.example)).

| Key | Purpose |
|---|---|
| `PTT_KEYCODE` / `PTT_DEVICE` | Push-to-talk binding (`t3-chan probe` writes these) |
| `T3_PROJECT` | Default project for new voice threads |
| `WHISPER_*` | whisper.cpp paths, language, mic, threads |
| `TTS_VOICE_EN` / `TTS_VOICE_FR` | Preset or Kokoro blend |
| `AVATAR_ENABLED` / `BUBBLE_ENABLED` | Live2D + speech bubble |
| `CONTROL_ENABLED` / `T3_CHAN_VISION_BACKEND` | Pilot desktop control |
| `EXPLAIN_STYLE` / `EXPLAIN_END_TTL_MS` | Explanation Mode stroke style (`clean` / `excalidraw`) and auto-clear TTL |

Compositor keybind tips (swallow mouse thumb buttons): [docs/COMPOSITORS.md](docs/COMPOSITORS.md).

---

## Architecture

| Component | Location | Role |
|---|---|---|
| `t3-chan` | `bin/t3-chan` | Orchestrator: PipeWire capture, whisper STT, T3 CLI bridge, acks, avatar/bubble IPC |
| `t3-chan-daemon` | `bin/t3-chan-daemon` | Unified supervisor running PTT, control, overlays, and avatar under `t3-chan.service` |
| `t3-chan-ptt` | `bin/t3-chan-ptt` | `evdev` push-to-talk daemon + `--probe` |
| `t3-chan-tts` | `bin/t3-chan-tts` | Kokoro-82M ONNX TTS, `pw-play`, lip-sync, word-synced captions |
| `t3-chan-bubble` | `bubble/t3-chan-bubble.c` | Wayland layer-shell speech bubble (Cairo/Pango) |
| `t3-chan-draw` | `draw/t3-chan-draw.c` | Wayland layer-shell click-through Excalidraw-style draw overlay |
| `t3-chan-control` | `bin/t3-chan-control` + `control/` | Pilot `/dev/uinput` daemon, draw overlay, capture, vision loop |
| Waifuland | `~/.local/share/t3-chan/waifuland` | Optional Live2D Cubism overlay (downloaded at install) |

### Tech stack

- **Shell**: main CLI orchestrator
- **Python 3**: PTT (`evdev`), TTS (`kokoro-onnx`), Pilot control
- **C**: Wayland speech bubble (`wayland-client`, `wlr-layer-shell`, Cairo, Pango)
- **Audio**: PipeWire (`pw-record` / `pw-play`), FFmpeg
- **Models** (downloaded at install): whisper.cpp GGML, Kokoro-82M ONNX, optional Live2D Cubism SDK via Waifuland
- **systemd**: single unified user service (`t3-chan.service`) supervising PTT, control, bubble, draw, and Waifuland

---

## Benchmarks

Benchmarks on our test machine:

| | |
|---|---|
| **Host** | Linux `6.12.115+` x86_64 |
| **CPU** | Intel Xeon, 8 cores @ 2400 MHz |
| **RAM** | 15 GiB |
| **Date** | 2026-12-15 |

| Metric | Result | How measured |
|---|---|---|
| Pilot input dispatch *(tool only — excludes LLM thinking)* | mean **0.0019 ms**, median **0.0012 ms** (n=50) | `t3-chan-control --dry-run benchmark --mode input --iterations 50` |
| Screenshot capture | **153–262 ms** | Pilot `screenshot` via `grim` on 1920×1200 Sway output |
| `wl-copy` paste path | median **0.96 ms** (wait); detach spawn **0.22 ms** | `wl-copy` under Sway, 40 runs, ~70-char Unicode string |
| STT (whisper.cpp `base`) | **913 ms** total (load 198 ms, encode 403 ms) on **4.29 s** audio | `whisper-cli -m ggml-base.bin -f` Kokoro sample WAV |
| TTS synth (warm) | **0.709 s** for **3.71 s** audio → **RTF 0.191** | `kokoro-onnx` `create()` after warm-up (`af_jessica`, speed 1.1) |
| TTS pipeline e2e | **2.64 s** for **4.29 s** audio → **RTF 0.616** | `t3-chan-tts --voice anime` (includes process/model load) |
| TTS time-to-first-audio | **≈0.71 s** after warm model | Full-sentence synth completes before `pw-play` (pipeline design) |

---

## License

`t3-chan` is **MIT**, see [LICENSE](LICENSE).

Third-party models and binaries (`whisper.cpp`, Kokoro-82M / `kokoro-onnx`, Waifuland, Live2D Cubism SDK Core & sample models) are **not** vendored here; they are fetched at install time under their own licenses. Pass `--accept-live2d-eula` only after reviewing Live2D's terms, or use `--no-avatar`.
