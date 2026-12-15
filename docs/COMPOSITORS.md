# Compositor Setup Guide

`t3-chan-ptt` reads raw `/dev/input/event*` streams directly from Linux `evdev`, which means push-to-talk works globally across **every** Wayland compositor and X11 window manager without compositor-specific plugins.

However, if you bind a mouse thumb button (`BTN_SIDE` / `MouseBack` or `BTN_EXTRA` / `MouseForward`), your compositor will still forward that click to focused apps (e.g., making your browser navigate Back/Forward) unless you swallow it in your compositor config.

---

## Niri (`~/.config/niri/config.kdl` or `cfg/keybinds.kdl`)

```kdl
binds {
    MouseBack    repeat=false allow-inhibiting=false hotkey-overlay-title=null { spawn "/usr/bin/true"; }
    MouseForward repeat=false allow-inhibiting=false hotkey-overlay-title=null { spawn "/usr/bin/true"; }
    // Optional: Accessibility Type-to-Talk prompt keybind (for non-speaking / quiet use)
    Mod+Shift+T  repeat=false { spawn "t3-chan" "type"; }
}
```

`niri` supports `wlr-layer-shell`, so both **Waifuland** and **t3-chan-bubble** work natively.

---

## Hyprland (`~/.config/hypr/hyprland.conf`)

```ini
# Swallow mouse side button (275 = BTN_SIDE, 276 = BTN_EXTRA)
bind = , mouse:275, exec, true
# Optional: Accessibility Type-to-Talk prompt keybind
bind = SUPER SHIFT, T, exec, t3-chan type
```

Hyprland supports `wlr-layer-shell` natively.

---

## Sway (`~/.config/sway/config`)

```ini
# Swallow mouse side button (button8 = Back, button9 = Forward)
bindsym --whole-window button8 nop
# Optional: Accessibility Type-to-Talk prompt keybind
bindsym $mod+Shift+t exec t3-chan type
```

Sway supports `wlr-layer-shell` natively.

---

## KDE Plasma (Wayland)

KDE Plasma supports `wlr-layer-shell` for overlay widgets. If you don't want mouse thumb buttons forwarded to browsers, bind a dedicated keyboard key (such as Right Alt or Scroll Lock) via `t3-chan probe`.

---

## GNOME Wayland / X11

GNOME's Mutter compositor and X11 do **not** implement `wlr-layer-shell`. Install in voice-only mode:

```bash
./install.sh --no-avatar
```

Push-to-talk (`t3-chan-ptt`), local Whisper.cpp STT, T3 Code bridging, and local Kokoro-82M TTS all work identically.
