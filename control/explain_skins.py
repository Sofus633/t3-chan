"""Persona-aware visual skins for Explanation Mode.

Skins customize the feel of floating detached explanation strokes—palette,
organic wobble, pressure taper, luminous glow, tracing tip, and subtle magic
or chalk accents—without ever adding UI boxes, panels, or window chrome.

When `skin="auto"`, the active skin adapts automatically to the live Waifuland
avatar model (e.g., Mao -> witch, Hiyori -> chalk, Haru -> ink, Rice -> celestial),
configured `PERSONA_NAME`, or `EXPLAIN_SKIN`.
"""
from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass, field
from typing import Any

DEFAULT_WAIFULAND_SOCK = os.environ.get(
    "WAIFULAND_SOCK",
    os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "waifuland.sock"),
)


@dataclass(frozen=True)
class ExplainSkin:
    """Visual styling profile for floating Explanation Mode strokes."""

    name: str
    display_name: str
    description: str
    # Organic stroke geometry
    wobble: float = 1.0  # Multiplier on organic hand-drawn curve drift (0.0 = geometric)
    bow: float = 0.022  # Subtle natural arc bow ratio on straight lines/arrows
    taper: float = 0.38  # End-cap pressure taper strength (0..0.75)
    pressure_var: float = 0.22  # Mid-stroke calligraphic width variation
    double_pass: bool = True  # Subtle airy hand-sketched secondary stroke pass
    double_pass_alpha: float = 0.36
    # Glow & readability halo (always detached, never a box/card)
    halo: bool = True
    halo_color: tuple[int, int, int, int] = (12, 10, 24, 130)
    halo_extra: int = 4
    glow_layers: tuple[tuple[int, float], ...] = ()  # (extra_width_px, alpha_factor)
    # Live tracing tip & subtle particles
    tip_style: str = "dot"  # wand_star | chalk_dust | ink_nib | star_comet | plasma | dot
    sparkle_density: float = 0.0  # Active tracing trail sparkles (0..1)
    settled_sparkles: float = 0.0  # Faint residual glints on completed strokes (0..1)
    chalk_grain: float = 0.0  # Dry chalk stipple along strokes (0..1)
    # Animation pacing
    default_fps: int = 26
    pixels_per_sec: float = 780.0
    # Default color & skin-specific palette remaps (RGB tuples)
    default_color: str = "violet"
    palette: dict[str, tuple[int, int, int]] = field(default_factory=dict)
    # Persona / model auto-matching keywords (lowercase substrings)
    keywords: tuple[str, ...] = ()


EXPLAIN_SKINS: dict[str, ExplainSkin] = {
    "witch": ExplainSkin(
        name="witch",
        display_name="Arcane Witch",
        description="Luminous spellcraft strokes with starlight gold/amethyst aura, wand-flick calligraphy, and glowing tip.",
        wobble=1.18,
        bow=0.032,
        taper=0.52,
        pressure_var=0.28,
        double_pass=True,
        double_pass_alpha=0.42,
        halo=True,
        halo_color=(16, 8, 34, 145),
        halo_extra=4,
        glow_layers=((10, 0.14), (5, 0.24)),
        tip_style="wand_glow",
        sparkle_density=0.0,
        settled_sparkles=0.0,
        chalk_grain=0.0,
        default_fps=26,
        pixels_per_sec=760.0,
        default_color="magic",
        palette={
            "magic": (212, 148, 255),
            "arcane": (192, 132, 252),
            "purple": (204, 136, 255),
            "violet": (184, 134, 255),
            "gold": (255, 214, 102),
            "amber": (255, 198, 92),
            "yellow": (255, 226, 128),
            "orange": (255, 166, 94),
            "cyan": (122, 238, 255),
            "sky": (146, 224, 255),
            "moon": (196, 236, 255),
            "blue": (132, 186, 255),
            "green": (110, 242, 184),
            "emerald": (82, 238, 174),
            "teal": (94, 236, 212),
            "rose": (255, 128, 192),
            "pink": (255, 154, 214),
            "red": (255, 112, 148),
            "white": (250, 246, 255),
            "star": (255, 244, 196),
        },
        keywords=(
            "mao",
            "witch",
            "mage",
            "wizard",
            "magic",
            "sorcer",
            "arcane",
            "spell",
            "megumin",
            "marisa",
            "elaina",
            "frieren",
        ),
    ),
    "chalk": ExplainSkin(
        name="chalk",
        display_name="Classroom Chalk",
        description="Warm hand-sketched pastel chalk strokes with soft dusty grain and chalk-tip puffs.",
        wobble=1.25,
        bow=0.028,
        taper=0.30,
        pressure_var=0.20,
        double_pass=True,
        double_pass_alpha=0.45,
        halo=True,
        halo_color=(14, 18, 24, 135),
        halo_extra=4,
        glow_layers=((4, 0.14),),
        tip_style="chalk_dust",
        sparkle_density=0.0,
        settled_sparkles=0.0,
        chalk_grain=0.72,
        default_fps=25,
        pixels_per_sec=740.0,
        default_color="chalk",
        palette={
            "chalk": (248, 246, 238),
            "white": (248, 246, 238),
            "amber": (255, 224, 138),
            "yellow": (255, 236, 153),
            "gold": (255, 224, 138),
            "cyan": (152, 228, 244),
            "sky": (166, 220, 252),
            "blue": (156, 200, 252),
            "green": (162, 236, 182),
            "rose": (252, 166, 184),
            "pink": (252, 182, 208),
            "violet": (208, 178, 250),
            "purple": (214, 176, 252),
            "orange": (255, 194, 140),
        },
        keywords=("hiyori", "chalk", "teacher", "sensei", "prof", "professor", "school", "class"),
    ),
    "ink": ExplainSkin(
        name="ink",
        display_name="Calligraphy Ink",
        description="Expressive fountain-pen and brush-ink strokes with crisp calligraphic taper and smooth flow.",
        wobble=0.95,
        bow=0.025,
        taper=0.62,
        pressure_var=0.38,
        double_pass=True,
        double_pass_alpha=0.28,
        halo=True,
        halo_color=(8, 12, 20, 150),
        halo_extra=4,
        glow_layers=(),
        tip_style="ink_nib",
        sparkle_density=0.0,
        settled_sparkles=0.0,
        chalk_grain=0.0,
        default_fps=26,
        pixels_per_sec=800.0,
        default_color="indigo",
        palette={
            "ink": (236, 242, 255),
            "indigo": (165, 180, 252),
            "amber": (251, 191, 36),
            "gold": (245, 208, 96),
            "cyan": (56, 210, 236),
            "green": (74, 222, 148),
            "rose": (251, 113, 133),
            "violet": (196, 148, 252),
            "white": (248, 250, 252),
        },
        keywords=("haru", "ink", "brush", "calligraph", "mentor", "writer", "artist", "scholar", "sumi"),
    ),
    "celestial": ExplainSkin(
        name="celestial",
        display_name="Celestial Starlight",
        description="Ethereal moonlight and silver strokes with soft aurora glow.",
        wobble=1.05,
        bow=0.030,
        taper=0.50,
        pressure_var=0.22,
        double_pass=True,
        double_pass_alpha=0.34,
        halo=True,
        halo_color=(10, 16, 36, 145),
        halo_extra=4,
        glow_layers=((8, 0.14), (4, 0.22)),
        tip_style="comet_glow",
        sparkle_density=0.0,
        settled_sparkles=0.0,
        chalk_grain=0.0,
        default_fps=26,
        pixels_per_sec=760.0,
        default_color="moon",
        palette={
            "moon": (210, 236, 255),
            "star": (255, 242, 186),
            "cyan": (144, 238, 255),
            "sky": (168, 222, 255),
            "amber": (255, 224, 136),
            "gold": (255, 224, 136),
            "violet": (192, 178, 255),
            "purple": (204, 182, 255),
            "green": (146, 244, 214),
            "rose": (252, 168, 218),
            "white": (244, 250, 255),
        },
        keywords=("rice", "celestial", "star", "moon", "spirit", "astral", "angel", "constellation", "mystic"),
    ),
    "neon": ExplainSkin(
        name="neon",
        display_name="Cyber Neon",
        description="High-energy synthwave plasma-traced strokes with vivid electric glow.",
        wobble=0.72,
        bow=0.018,
        taper=0.28,
        pressure_var=0.14,
        double_pass=False,
        double_pass_alpha=0.0,
        halo=True,
        halo_color=(6, 10, 20, 150),
        halo_extra=5,
        glow_layers=((14, 0.16), (7, 0.30)),
        tip_style="plasma",
        sparkle_density=0.45,
        settled_sparkles=0.0,
        chalk_grain=0.0,
        default_fps=28,
        pixels_per_sec=920.0,
        default_color="cyan",
        palette={
            "cyan": (0, 245, 255),
            "sky": (56, 224, 255),
            "rose": (255, 46, 150),
            "pink": (255, 78, 196),
            "amber": (255, 212, 0),
            "yellow": (255, 238, 32),
            "green": (42, 255, 138),
            "lime": (164, 255, 42),
            "violet": (186, 78, 255),
            "purple": (208, 66, 255),
            "white": (240, 252, 255),
        },
        keywords=("neon", "cyber", "hacker", "bot", "robot", "synth", "mecha", "tech", "ai"),
    ),
    "minimal": ExplainSkin(
        name="minimal",
        display_name="Minimal Sketch",
        description="Clean organic hand-drawn strokes with dark contrast halo and no extra particles.",
        wobble=0.85,
        bow=0.020,
        taper=0.32,
        pressure_var=0.16,
        double_pass=False,
        double_pass_alpha=0.0,
        halo=True,
        halo_color=(10, 14, 24, 140),
        halo_extra=4,
        glow_layers=(),
        tip_style="dot",
        sparkle_density=0.0,
        settled_sparkles=0.0,
        chalk_grain=0.0,
        default_fps=26,
        pixels_per_sec=820.0,
        default_color="cyan",
        palette={},
        keywords=("minimal", "clean", "plain", "default", "simple"),
    ),
}

SKIN_NAMES: tuple[str, ...] = tuple(EXPLAIN_SKINS.keys())


def detect_waifuland_model(sock_path: str | None = None, timeout: float = 0.15) -> str | None:
    """Query the live Waifuland avatar daemon for its active model name (best-effort)."""
    path = sock_path or DEFAULT_WAIFULAND_SOCK
    if not path or not os.path.exists(path):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(path)
            s.sendall(b'{"command":"get_status"}\n')
            data = b""
            while b"\n" not in data and len(data) < 8192:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
        line = data.split(b"\n", 1)[0].decode("utf-8", errors="replace").strip()
        if not line:
            return None
        obj = json.loads(line)
        if isinstance(obj, dict) and obj.get("ok"):
            model = str(obj.get("model") or "").strip()
            return model or None
    except (OSError, ValueError):
        return None
    return None


def _match_skin_from_text(text: str | None) -> str | None:
    if not text:
        return None
    low = text.strip().lower()
    if not low:
        return None
    if low in EXPLAIN_SKINS:
        return low
    for skin_name, skin in EXPLAIN_SKINS.items():
        for kw in skin.keywords:
            if kw in low:
                return skin_name
    return None


def resolve_explain_skin(
    skin: str | None = None,
    *,
    persona_name: str | None = None,
    avatar_model: str | None = None,
    waifuland_sock: str | None = None,
    fallback: str = "witch",
    query_waifuland: bool = True,
) -> ExplainSkin:
    """Resolve an Explanation Mode skin name or 'auto' into a concrete ExplainSkin.

    Priority:
      1. Explicit non-auto `skin` argument
      2. `EXPLAIN_SKIN` environment variable (if set and not 'auto')
      3. Active Waifuland avatar model (explicit `avatar_model` or live IPC query)
      4. `persona_name` (or `PERSONA_NAME` env var)
      5. `fallback` (defaults to 'witch')
    """
    candidates: list[str | None] = []
    if skin and str(skin).strip().lower() not in ("", "auto"):
        candidates.append(str(skin))
    env_skin = os.environ.get("EXPLAIN_SKIN", "").strip()
    if env_skin and env_skin.lower() != "auto":
        candidates.append(env_skin)

    for cand in candidates:
        matched = _match_skin_from_text(cand)
        if matched:
            return EXPLAIN_SKINS[matched]

    model = avatar_model
    if not model and query_waifuland:
        model = detect_waifuland_model(waifuland_sock)
    matched_model = _match_skin_from_text(model)
    if matched_model:
        return EXPLAIN_SKINS[matched_model]

    pname = persona_name or os.environ.get("PERSONA_NAME", "")
    matched_persona = _match_skin_from_text(pname)
    if matched_persona:
        return EXPLAIN_SKINS[matched_persona]

    fb = _match_skin_from_text(fallback) or "minimal"
    return EXPLAIN_SKINS[fb]


def skin_color_rgba(
    skin: ExplainSkin,
    color_spec: str | tuple[int, ...] | list[int] | None,
    base_parser: Any,
    opacity: float | None = None,
) -> tuple[int, int, int, int]:
    """Resolve a color name/hex/tuple through the active skin palette."""
    if color_spec is None:
        key = skin.default_color
        if key in skin.palette:
            rgb = skin.palette[key]
            a = 248 if opacity is None else max(0, min(255, int(round(max(0.0, min(1.0, float(opacity))) * 255))))
            return (rgb[0], rgb[1], rgb[2], a)
        return base_parser(key, default="violet", opacity=opacity)
    if isinstance(color_spec, str):
        key = color_spec.strip().lower()
        if key in skin.palette:
            rgb = skin.palette[key]
            a = 248 if opacity is None else max(0, min(255, int(round(max(0.0, min(1.0, float(opacity))) * 255))))
            return (rgb[0], rgb[1], rgb[2], a)
    return base_parser(color_spec, default=skin.default_color, opacity=opacity)


def list_explain_skins() -> list[dict[str, Any]]:
    """Return serializable metadata for all available Explanation Mode skins."""
    return [
        {
            "name": s.name,
            "display_name": s.display_name,
            "description": s.description,
            "tip_style": s.tip_style,
            "keywords": list(s.keywords),
        }
        for s in EXPLAIN_SKINS.values()
    ]
