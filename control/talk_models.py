"""Talk-model catalog and persistence for the overlay right-click menu."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from typing import Any

# Option ids T3 treats as the reasoning control. Carrying one of these onto a
# different model leaves the previous model's reasoning in place.
REASONING_OPTION_IDS = frozenset({
    "reasoningEffort",
    "effort",
    "reasoning",
    "variant",
    "reasoning_effort",
    "thinking_level",
    "thought_level",
})

PROVIDER_LABELS: dict[str, str] = {
    "": "Default",
    "antigravity": "Antigravity",
    "claudeAgent": "Claude",
    "codex": "Codex",
    "cursor": "Cursor",
    "fx": "FX",
    "grok": "Grok",
    "kiro": "Kiro",
    "muse": "Muse",
    "opencode": "OpenCode",
    "pi": "Pi",
}

DEFAULT_CATALOG: tuple[tuple[str, str, str], ...] = (
    ("", "", "Project default"),
    ("antigravity", "gemini-4-neon", "Gemini Neon"),
    ("antigravity", "gemini-4-carbon", "Gemini Carbon"),
    ("antigravity", "claude-opus-5-5", "Claude Opus 5.5"),
    ("claudeAgent", "claude-opus-5-6", "Claude Opus 5.6"),
    ("claudeAgent", "claude-sonnet-5-6", "Claude Sonnet 5.6"),
    ("codex", "gpt-6-luna", "GPT-6-Luna"),
    ("cursor", "grok-4.6", "Grok 4.6"),
    ("cursor", "grok-4.7", "Grok 4.7"),
    ("cursor", "composer-2.5", "Composer 2.5"),
    ("cursor", "claude-opus-5-5", "Claude Opus 5.5"),
    ("grok", "grok-4.6", "Grok 4.6"),
    ("grok", "grok-4.5", "Grok 4.5"),
    ("opencode", "opencode/big-pickle", "Big Pickle"),
)


def config_path() -> str:
    explicit = os.environ.get("T3_CHAN_CONFIG", "").strip()
    if explicit:
        return explicit
    xdg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(xdg, "t3-chan", "config")


def thread_file_path() -> str:
    return thread_candidates()[0]


def thread_candidates() -> list[str]:
    xdg = os.environ.get("XDG_STATE_HOME", os.path.expanduser("~/.local/state"))
    return [os.path.join(xdg, name, "current_thread") for name in ("t3-chan", "t3-voice")]


def _default_config_path() -> str:
    xdg = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(xdg, "t3-chan", "config")


def configs_to_write() -> list[str]:
    """Primary t3-chan config, plus the live t3-voice config when we are writing the real one."""
    primary = config_path()
    paths = [primary]
    try:
        same = os.path.realpath(primary) == os.path.realpath(_default_config_path())
    except OSError:
        same = False
    if not same:
        return paths
    voice = os.path.join(os.path.dirname(os.path.dirname(primary)), "t3-voice", "config")
    if os.path.isfile(voice) and os.path.realpath(voice) not in {os.path.realpath(p) for p in paths}:
        paths.append(voice)
    return paths


def settings_path() -> str:
    explicit = os.environ.get("T3_CHAN_T3_SETTINGS", "").strip()
    if explicit:
        return explicit
    home = os.environ.get("T3CODE_HOME", os.path.expanduser("~/.t3"))
    return os.path.join(home, "userdata", "settings.json")


def provider_display_name(provider: str, custom_label: str | None = None) -> str:
    if custom_label and custom_label.strip():
        return _clean_label(custom_label)
    pid = str(provider or "").strip()
    if pid in PROVIDER_LABELS:
        return PROVIDER_LABELS[pid]
    return _clean_label(pid.replace("-", " ").replace("_", " ").title()) or "Default"


def _provider_instances_meta(settings_file: str | None = None) -> dict[str, dict[str, str]]:
    """Return enabled provider instance metadata from T3 settings.json."""
    path = settings_file or settings_path()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    instances = data.get("providerInstances")
    if not isinstance(instances, dict):
        return {}
    meta: dict[str, dict[str, str]] = {}
    for pid, inst in instances.items():
        if isinstance(inst, dict) and inst.get("enabled") is False:
            continue
        driver = ""
        label = ""
        if isinstance(inst, dict):
            driver = str(inst.get("driverKind") or inst.get("driver") or "").strip()
            label = str(inst.get("label") or inst.get("name") or "").strip()
        meta[str(pid)] = {"driver": driver or str(pid), "label": label}
    return meta


def _load_provider_cache(provider_id: str, cache_name: str | None = None) -> list[tuple[str, str, str]]:
    home = os.environ.get("T3CODE_HOME", os.path.expanduser("~/.t3"))
    path = os.path.join(home, "caches", f"{cache_name or provider_id}.json")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return []
    rows: list[tuple[str, str, str]] = []
    for model in models:
        if not isinstance(model, dict):
            continue
        slug = str(model.get("slug") or "").strip()
        name = str(model.get("name") or slug).strip()
        if slug and name:
            rows.append((provider_id, slug, name))
    return rows


def _discover_provider_catalog(enabled: set[str] | None = None) -> tuple[tuple[str, str, str], ...]:
    """Load installed model catalogs for all T3 providers, grouped by provider."""
    meta = _provider_instances_meta()
    home = os.environ.get("T3CODE_HOME", os.path.expanduser("~/.t3"))
    caches_dir = os.path.join(home, "caches")

    provider_ids: list[str] = []
    seen_pids: set[str] = set()

    def _add_pid(pid: str) -> None:
        if not pid or pid in seen_pids:
            return
        if enabled is not None and pid not in enabled:
            return
        seen_pids.add(pid)
        provider_ids.append(pid)

    # 1. Enabled provider instances from T3 settings.json
    for pid in meta:
        _add_pid(pid)

    # 2. Any provider cache files present in ~/.t3/caches/*.json
    try:
        cache_files = sorted(os.listdir(caches_dir))
    except OSError:
        cache_files = []
    for fname in cache_files:
        if not fname.endswith(".json"):
            continue
        pid = fname[:-5]
        if _load_provider_cache(pid):
            _add_pid(pid)

    # 3. Fallback providers from DEFAULT_CATALOG when caches/settings are absent
    for pid, _, _ in DEFAULT_CATALOG:
        if pid:
            _add_pid(pid)

    # Sort providers alphabetically by display name for clean, predictable grouping
    provider_ids.sort(key=lambda p: provider_display_name(p, meta.get(p, {}).get("label")).lower())

    rows: list[tuple[str, str, str]] = [("", "", "Project default")]
    for pid in provider_ids:
        cached = _load_provider_cache(pid)
        if not cached:
            driver = meta.get(pid, {}).get("driver")
            if driver and driver != pid:
                cached = _load_provider_cache(pid, driver)
        if cached:
            rows.extend(cached)
        else:
            fallback = [row for row in DEFAULT_CATALOG if row[0] == pid]
            rows.extend(fallback)
    return tuple(rows)


def _read_config_map(path: str | None = None) -> dict[str, str]:
    cfg: dict[str, str] = {}
    path = path or config_path()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return cfg
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        cfg[key.strip()] = val.strip().strip('"').strip("'")
    return cfg


def _legacy_voice_config_path(primary: str) -> str:
    return os.path.join(os.path.dirname(os.path.dirname(primary)), "t3-voice", "config")


def _write_config_var(key: str, val: str, path: str | None = None) -> None:
    path = path or config_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    text = ""
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        # When creating the primary t3-chan config for the first time, seed it from
        # the legacy t3-voice config so we don't shadow T3_PROJECT, WHISPER_DIR, etc.
        try:
            is_default_primary = os.path.realpath(path) == os.path.realpath(_default_config_path())
        except OSError:
            is_default_primary = False
        if is_default_primary:
            legacy = _legacy_voice_config_path(path)
            if os.path.isfile(legacy):
                try:
                    with open(legacy, encoding="utf-8", errors="replace") as f:
                        text = f.read()
                except OSError:
                    text = ""
    line = f'{key}="{val}"'
    pat = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    if pat.search(text):
        text = pat.sub(line, text, count=1)
    else:
        text = text.rstrip("\n") + ("\n" if text.strip() else "") + line + "\n"
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def _write_config_vars(values: dict[str, str]) -> None:
    for path in configs_to_write():
        for key, val in values.items():
            _write_config_var(key, val, path)


def read_current_talk_model(path: str | None = None) -> dict[str, str]:
    cfg = _read_config_map(path)
    provider = str(cfg.get("T3_PROVIDER", "")).strip()
    model = str(cfg.get("T3_MODEL", "")).strip()
    return {"provider": provider, "model": model}


def enabled_providers(settings_file: str | None = None) -> set[str] | None:
    """Return enabled T3 provider instance ids, or None if settings are unavailable."""
    path = settings_file or settings_path()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    instances = data.get("providerInstances")
    if not isinstance(instances, dict):
        return None
    enabled: set[str] = set()
    for pid, inst in instances.items():
        if isinstance(inst, dict) and inst.get("enabled") is False:
            continue
        enabled.add(str(pid))
    return enabled or None


def _clean_label(text: str) -> str:
    return (
        str(text or "")
        .replace("|", "/")
        .replace(":", " ")
        .replace("\n", " ")
        .replace("\r", " ")
        .strip()
    )[:42]


def model_key(provider: str, model: str) -> str:
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if not provider and not model:
        return "default"
    return f"{provider}/{model}"


def catalog_entries(
    *,
    current: dict[str, str] | None = None,
    enabled: set[str] | None = None,
    catalog: tuple[tuple[str, str, str], ...] | None = None,
) -> list[dict[str, Any]]:
    current = current or {"provider": "", "model": ""}
    cur_key = model_key(current.get("provider", ""), current.get("model", ""))
    meta = _provider_instances_meta()
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    source_catalog = catalog if catalog is not None else _discover_provider_catalog(enabled=enabled)
    for provider, model, label in source_catalog:
        key = model_key(provider, model)
        if key in seen:
            continue
        if provider and enabled is not None and provider not in enabled:
            continue
        seen.add(key)
        rows.append({
            "provider": provider,
            "provider_label": provider_display_name(provider, meta.get(provider, {}).get("label")),
            "model": model,
            "label": _clean_label(label),
            "key": key,
            "current": key == cur_key,
        })
    if cur_key not in seen:
        provider = str(current.get("provider", "")).strip()
        model = str(current.get("model", "")).strip()
        label = _clean_label(model or "Project default")
        entry = {
            "provider": provider,
            "provider_label": provider_display_name(provider, meta.get(provider, {}).get("label")),
            "model": model,
            "label": label,
            "key": cur_key,
            "current": True,
        }
        insert_at = next((idx for idx, r in enumerate(rows) if r["provider"] == provider), None)
        if insert_at is None:
            insert_at = 1 if rows and rows[0]["provider"] == "" else 0
        rows.insert(insert_at, entry)
    return rows


def overlay_catalog_line(entries: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for row in entries:
        parts.append(f"{row['key']}:{row['label']}")
    return "|".join(parts)


def list_talk_models() -> dict[str, Any]:
    current = read_current_talk_model()
    entries = catalog_entries(current=current, enabled=enabled_providers())
    current_row = next((r for r in entries if r["current"]), entries[0] if entries else {
        "provider": "", "model": "", "label": "Project default", "key": "default", "current": True,
    })
    return {
        "ok": True,
        "current": current_row,
        "models": entries,
        "overlay": overlay_catalog_line(entries),
    }


def _provider_cache_path(provider: str) -> str:
    home = os.environ.get("T3CODE_HOME", os.path.expanduser("~/.t3"))
    return os.path.join(home, "caches", f"{provider}.json")


def reasoning_option_for(provider: str, model: str) -> dict[str, str] | None:
    """Default reasoning option for this model, from the installed T3 catalog."""
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if not provider or not model:
        return None
    try:
        with open(_provider_cache_path(provider), encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    models = data.get("models") if isinstance(data, dict) else None
    if not isinstance(models, list):
        return None
    match = next((row for row in models if isinstance(row, dict) and row.get("slug") == model), None)
    if not isinstance(match, dict):
        return None
    descriptors = ((match.get("capabilities") or {}).get("optionDescriptors") or [])
    if not isinstance(descriptors, list):
        return None
    for desc in descriptors:
        if not isinstance(desc, dict) or desc.get("type") != "select":
            continue
        option_id = str(desc.get("id") or "").strip()
        if desc.get("role") != "reasoning" and option_id not in REASONING_OPTION_IDS:
            continue
        value = desc.get("currentValue")
        if not isinstance(value, str) or not value:
            options = desc.get("options") if isinstance(desc.get("options"), list) else []
            default = next((opt for opt in options if isinstance(opt, dict) and opt.get("isDefault")), None)
            value = default.get("id") if isinstance(default, dict) else None
        if isinstance(value, str) and value and option_id:
            return {"id": option_id, "value": value}
    return None


def _read_thread_ids() -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    seen: set[str] = set()
    for path in thread_candidates():
        try:
            tid = open(path, encoding="utf-8", errors="replace").read().strip()
        except OSError:
            continue
        if tid and tid not in seen:
            seen.add(tid)
            found.append((path, tid))
    return found


def _clear_thread_files() -> None:
    for path in thread_candidates():
        try:
            os.unlink(path)
        except OSError:
            pass


def _t3_bin() -> str:
    explicit = os.environ.get("T3_CHAN_T3_BIN", "").strip()
    if explicit:
        return explicit
    found = shutil.which("t3") or ""
    if found:
        return found
    fallback = os.path.expanduser("~/.t3/bin/t3")
    return fallback if os.access(fallback, os.X_OK) else ""


def apply_model_to_open_threads(provider: str, model: str, reasoning: dict[str, str] | None) -> bool:
    """Point the live T3 thread at this model and its own reasoning default.

    Returns True when at least one open thread accepted the change. On failure
    the caller drops the stored thread so the next message starts clean.
    """
    if os.environ.get("T3_CHAN_SKIP_MODEL_APPLY") == "1":
        return False
    if not provider or not model:
        return False
    t3 = _t3_bin()
    if not t3:
        return False
    threads = _read_thread_ids()
    if not threads:
        return False
    ok_any = False
    for path, tid in threads:
        cmd = [t3, "thread", "configure", tid, "--provider", provider, "--model", model]
        if reasoning:
            cmd.extend(["--option", f"{reasoning['id']}={reasoning['value']}"])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            proc = None
        if proc is not None and proc.returncode == 0:
            ok_any = True
            continue
        try:
            os.unlink(path)
        except OSError:
            pass
    return ok_any


def _resolve_talk_model(
    provider: str,
    model: str,
    enabled: set[str] | None,
) -> tuple[str, str, str | None]:
    """Normalize and validate (provider, model) against enabled T3 providers.

    Handles single-arg slash specs (e.g. ``opencode/colibri/qwen4`` or
    ``colibri/qwen4``) and mistakenly split nested slugs (e.g. provider
    ``colibri``, model ``qwen4`` -> ``opencode`` / ``colibri/qwen4``).
    Returns ``(provider, model, error_message)``.
    """
    provider = str(provider or "").strip()
    model = str(model or "").strip()
    if provider in ("", "default", "-"):
        return "", "", None

    catalog = _discover_provider_catalog(enabled=enabled)

    # Already a valid enabled provider with an explicit model
    if model and (enabled is None or provider in enabled):
        return provider, model, None

    combined = f"{provider}/{model}" if model else provider

    # 1. Exact full key match (e.g. "opencode/colibri/qwen4" or "antigravity/gemini-4-neon")
    for p, m, _ in catalog:
        if p and m and model_key(p, m) == combined:
            return p, m, None

    # 2. Exact model slug match across enabled providers (e.g. "colibri/qwen4" -> opencode)
    slug_matches = [(p, m) for p, m, _ in catalog if p and m == combined]
    if len(slug_matches) == 1:
        return slug_matches[0][0], slug_matches[0][1], None

    # 3. Single-arg "provider/model" where provider is enabled (even if not in cache yet)
    if not model and "/" in provider:
        p_part, m_part = provider.split("/", 1)
        p_part, m_part = p_part.strip(), m_part.strip()
        if p_part and m_part and (enabled is None or p_part in enabled):
            return p_part, m_part, None

    if not model:
        return provider, model, "model is required with provider"

    if enabled is not None and provider not in enabled:
        avail = ", ".join(sorted(enabled))
        return (
            provider,
            model,
            f"Provider '{provider}' is not enabled in T3 Code (enabled: {avail})",
        )

    return provider, model, None


def set_talk_model(provider: str | None, model: str | None) -> dict[str, Any]:
    enabled = enabled_providers()
    provider, model, err = _resolve_talk_model(provider or "", model or "", enabled)
    if err:
        return {"ok": False, "error": err}
    reasoning = reasoning_option_for(provider, model)
    _write_config_vars({
        "T3_PROVIDER": provider,
        "T3_MODEL": model,
        "T3_REASONING_OPTION": reasoning["id"] if reasoning else "",
        "T3_REASONING_VALUE": reasoning["value"] if reasoning else "",
    })
    applied = apply_model_to_open_threads(provider, model, reasoning)
    if not applied:
        _clear_thread_files()
    listed = list_talk_models()
    return {
        "ok": True,
        "provider": provider,
        "model": model,
        "reasoning": reasoning,
        "label": listed["current"]["label"],
        "current": listed["current"],
        "models": listed["models"],
        "overlay": listed["overlay"],
        "thread_reset": not applied,
        "thread_updated": applied,
    }
