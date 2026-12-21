# Explanation Mode

Explanation Mode lets **t3-chan** explain concepts, code, diagrams, or anything on your screen in a **synchronized step-by-step sequence**—speaking with local Kokoro TTS while incrementally sketching **detached floating basic shapes** directly over the transparent Wayland overlay canvas.

## Design Philosophy: Detached Basic Shapes Only

Explanation Mode intentionally avoids building UI scenes, cards, badges, floating toolbars, or text boxes:

- **Only minimal floating strokes** are rendered directly on the click-through transparent layer-shell canvas (`t3-chan-draw`), looking completely detached from any application windows.
- **Organic hand-drawn tracing**: arrows, lines, circles, rectangles, and single-line floating handwriting (`write` / `handwrite`) curve gently with smooth natural drift, pressure taper, hand-flicked arrowheads, and progressive ~26 fps live tracing synchronized to each spoken step's audio duration (via fast double-buffered `RAW` BGRA frames).
- **Persona-aware visual skins (`skin="auto"`)**: automatically adapts to the live Waifuland avatar or persona (`Mao` → **witch** with luminous arcane glow & sparkling wand trail, `Hiyori` → **chalk**, `Haru` → **ink**, `Rice` → **celestial**, plus `neon` and `minimal`).
- **No UI chrome or cards**: the floating Excalidraw edit panel is always disabled (`show_panel=False`), and all pill labels, captions, text boxes, callouts, badges, images, highlights, and shape fills are automatically stripped.
- **True-aspect circles**: `circle` radii are scaled uniformly using `min(width, height)` so circles stay true circles on ultrawide / 16:9 monitors rather than stretching into ovals.
- **Zero-gap TTS synchronization**: `t3-chan-tts --sequence` loads Kokoro **once** and pre-synthesizes step `i+1` while step `i` is playing, tracing step `i`'s shape deltas right as its audio plays.

---

## Allowed Shapes & Sanitization

Only shapes in `EXPLAIN_ALLOWED_TYPES` (`control/draw_overlay.py`) are permitted in Explanation Mode:

| Category | Allowed Types |
| --- | --- |
| Lines & freehand | `line`, `polyline`, `freehand` |
| Arrows | `arrow`, `double_arrow`, `curved_arrow`, `elbow_arrow` |
| Outlined geometry | `circle`, `ellipse`, `rect`, `box` |
| Pointers | `target`, `crosshair` |
| Floating handwriting | `write`, `handwrite` (single-line organic vector strokes, zero box/card) |

Any other element type (`text`, `label`, `callout`, `badge`, `image`, `highlight`, or unknown types) is automatically dropped by `sanitize_explain_elements()`.

---

## Persona Visual Skins (`--skin`)

Explanation Mode includes built-in skins that change the organic feel, palette, aura, and live tracing tip while staying 100% detached from windows:

| Skin | Auto-matched Models / Personas | Visual Feel |
| --- | --- | --- |
| `witch` | `Mao`, witch, mage, wizard, magic, Frieren, Megumin, Marisa | Luminous arcane aura, starlight gold/amethyst/moonlight palette, wand-flick calligraphy, twinkling 4-point star sparkles trailing the tracing tip |
| `chalk` | `Hiyori`, teacher, sensei, professor | Warm pastel chalk strokes with soft dusty grain and chalk-tip puffs |
| `ink` | `Haru`, artist, writer, mentor, scholar | Expressive calligraphy nib strokes with smooth pressure variation |
| `celestial` | `Rice`, spirit, star, moon, astral | Ethereal moonlight/silver constellation strokes with comet-tail trace |
| `neon` | cyber, hacker, bot, synth | Vivid synthwave glow with plasma trace tip |
| `minimal` | minimal, plain (fallback) | Clean organic hand-drawn strokes with dark contrast halo and no particles |

Run `t3-chan explain skins` to inspect available skins and see which skin `auto` currently selects.

The following attributes are stripped from every element in Explanation Mode:

`label`, `text`, `caption`, `fill`, `bg`, `background`, `panel`, `shadow_card`, `fill_opacity`

Preserved attributes include: `id`, `group`, coordinates (`x`, `y`, `cx`, `cy`, `r`, `rx`, `ry`, `x1`, `y1`, `x2`, `y2`, `w`, `h`, `points`), `color`, `width`, `dashed`, `rough`, `head`, `arrow_size`, `curve`, `orientation`, `closed`, `radius`, `opacity`, `coord_space`.

---

## Sequence JSON Schema

A sequence can be passed as a JSON object or as a bare JSON list of steps.

### Top-Level Fields

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `style` | `"clean" \| "excalidraw"` | `"clean"` | Clean natural strokes or extra-sketchy rough strokes |
| `skin` | `"auto" \| "witch" \| "chalk" \| "ink" \| "celestial" \| "neon" \| "minimal"` | `"auto"` | Persona visual skin (adapts to active avatar/persona) |
| `animate` | `bool` | `true` | Progressively trace strokes in real time as each step speaks |
| `coord_space` | `"norm1000" \| "norm1" \| "focused" \| "global"` | `"norm1000"` | Default coordinate space (`0..1000` on focused monitor) |
| `clear_on_start` | `bool` | `true` | Clear existing shapes before step 1 |
| `clear_on_end` | `bool` | `false` | Clear shapes immediately when the sequence finishes |
| `end_ttl_ms` | `int \| null` | `5000` | Auto-clear shapes N ms after finishing (when `clear_on_end` is `false`) |
| `steps` | `list[Step]` | `[]` | Ordered explanation steps |

### Per-Step Fields

| Field | Type | Default | Description |
| --- | --- | --- | --- |
| `say` | `string` | `""` | Spoken narration for this step (synthesized with Kokoro TTS + lip-sync + bubble) |
| `draw` | `list[Shape]` | `[]` | Basic shapes to add right as this step starts (sanitized automatically) |
| `clear` | `bool` | `false` | Clear previous shapes before applying this step |
| `remove` | `string \| list[string]` | `[]` | Remove specific element IDs before drawing this step |
| `remove_group` | `string \| list[string]` | `[]` | Remove all elements with matching `group` tag(s) before drawing |
| `pause_ms` | `int` | `200` | Interruptible pause after this step finishes |

### Example Sequence

```json
{
  "style": "clean",
  "coord_space": "norm1000",
  "clear_on_start": true,
  "clear_on_end": false,
  "end_ttl_ms": 5000,
  "steps": [
    {
      "say": "First, look at the input handler on the left.",
      "draw": [
        {"type": "circle", "x": 240, "y": 360, "r": 55, "color": "cyan", "width": 4, "group": "intro"}
      ],
      "pause_ms": 200
    },
    {
      "say": "Events flow along this curved path into the worker.",
      "draw": [
        {"type": "curved_arrow", "x1": 295, "y1": 360, "x2": 640, "y2": 360, "curve": -0.25, "color": "amber", "width": 4, "group": "flow"},
        {"type": "rect", "x1": 650, "y1": 280, "x2": 820, "y2": 440, "color": "green", "width": 4, "group": "flow"}
      ],
      "pause_ms": 250
    },
    {
      "say": "And notice we can clear just the first circle while keeping the main flow.",
      "remove_group": "intro",
      "draw": [
        {"type": "target", "x": 735, "y": 360, "color": "rose", "width": 4}
      ],
      "pause_ms": 200
    }
  ]
}
```

---

## CLI Usage

### Via `t3-chan` or `t3-chan-control`

```bash
# Run an inline JSON sequence (synchronized speech + detached basic shapes)
t3-chan explain --json '{
  "steps": [
    {"say": "Start here.", "draw": [{"type": "circle", "x": 300, "y": 400, "r": 50, "color": "cyan"}]},
    {"say": "Then follow this arrow.", "draw": [{"type": "arrow", "x1": 350, "y1": 400, "x2": 650, "y2": 400, "color": "amber"}]}
  ]
}'

# Run from a JSON file or stdin
t3-chan explain --file explanation.json
cat explanation.json | t3-chan explain --stdin

# Autonomous vision explanation of a topic on your current screen
t3-chan explain "how this pipeline works" --backend auto

# Silent / headless dry-run with per-step PNG frame capture
t3-chan-control explain --file explanation.json --dry-run --frames-dir /tmp/explain-frames

# Clear overlay immediately
t3-chan explain clear
```

### Options on `t3-chan-control explain`

- `--style clean|excalidraw`: override stroke style (default `clean`, or `EXPLAIN_STYLE` env/config)
- `--space norm1000|norm1|focused|global`: override coordinate space
- `--no-tts`: render shapes and pauses without Kokoro speech
- `--dry-run`: run completely headless without touching the live overlay or audio
- `--clear-on-end`: clear shapes immediately upon completion
- `--end-ttl-ms <ms>`: auto-clear shapes after `<ms>` milliseconds (default `5000`, or `EXPLAIN_END_TTL_MS`)
- `--frames-dir <dir>`: save `step_001.png`, `step_002.png`, ... for inspection or testing
- `--backend auto|local|http|ollama|stream|t3`: vision backend for autonomous topic explanations
- `--no-auto-hide`: keep the Live2D avatar visible after the sequence completes

### Low-Level Overlay & TTS Commands

```bash
# Draw detached basic shapes directly via draw scheme --explain
t3-chan-control draw scheme --explain '[{"type":"arrow","x1":200,"y1":300,"x2":500,"y2":300,"color":"cyan","group":"g1"}]'

# Remove a single element or a named group
t3-chan-control draw remove el-1
t3-chan-control draw remove-group g1

# Invoke the synchronized TTS + draw sequencer directly
t3-chan-tts --sequence explanation.json
cat explanation.json | t3-chan-tts --sequence -
```

---

## Voice Commands & AI Agent Usage

When talking to **t3-chan** in a voice session:

- Ask to **explain** something — **"explain ..."**, **"can you explain ..."**, **"explanation mode ..."**, **"explain on screen ..."** (French: **"explique ..."**, **"explique-moi ..."**, **"mode explication ..."**, **"explique sur l'écran ..."**). Every model then gets a live Explanation Mode sequence instead of a text-only answer.
- Say **"clear drawings"** / **"clear the screen"** (French: **"efface le dessin"** / **"efface l'écran"**) to clear the overlay immediately without waiting for an LLM round-trip.
- Interrupting TTS (`SIGTERM` / `SIGINT` or starting a new speech turn) immediately stops playback and clears the Explanation Mode overlay cleanly.

---

## Python API

```python
from control.explain import ExplainOverlaySession, normalize_sequence, run_sequence, explain_topic
from control.draw_overlay import EXPLAIN_ALLOWED_TYPES, sanitize_explain_elements

result = run_sequence(
    {
        "steps": [
            {"say": "Look here.", "draw": [{"type": "circle", "x": 300, "y": 300, "r": 45, "color": "cyan"}]},
            {"say": "It points over here.", "draw": [{"type": "arrow", "x1": 345, "y1": 300, "x2": 620, "y2": 300, "color": "rose"}]},
        ]
    },
    use_tts=True,
)
```
