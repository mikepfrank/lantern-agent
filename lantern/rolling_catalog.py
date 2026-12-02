"""Codex 0.169 model metadata for the local carrier in pinned rolling mode."""

import json
from pathlib import Path


# The real Qwen window is enforced by the rolling gateway. This native ceiling
# leaves ample room for the entire 32 MiB carrier plus Codex's retained-reasoning
# estimates. Its 90% compaction threshold also exceeds the carrier bound.
CARRIER_WINDOW = 1 << 30
CARRIER_EFFECTIVE_PERCENT = 95
CARRIER_EFFECTIVE_WINDOW = CARRIER_WINDOW * CARRIER_EFFECTIVE_PERCENT // 100
CARRIER_DISPLAY_NAME = f"Lantern pinned rolling ({CARRIER_WINDOW} native tokens)"


def write_catalog(directory, model, instructions):
    # Match the unknown-model defaults in rust-v0.169.0 models-manager/model_info.rs.
    # The native app requires an instruction template even though the thread always
    # supplies its own baseInstructions. Keep its default image and tool behavior.
    record = {
        "slug": model,
        "display_name": CARRIER_DISPLAY_NAME,
        "supported_reasoning_levels": [],
        "shell_type": "unified_exec",
        "visibility": "none",
        "supported_in_api": True,
        "priority": 99,
        "model_messages": {"instructions_template": instructions},
        "include_apps_usage_instructions": False,
        "default_reasoning_summary": "auto",
        "support_verbosity": False,
        "truncation_policy": {"mode": "bytes", "limit": 10000},
        "experimental_supported_tools": [],
        "input_modalities": ["text", "image"],
        "effective_context_window_percent": CARRIER_EFFECTIVE_PERCENT,
        "context_window": CARRIER_WINDOW,
        "max_context_window": CARRIER_WINDOW,
        "auto_compact_token_limit": CARRIER_WINDOW,
    }
    path = Path(directory) / "models.json"
    path.write_text(json.dumps({"models": [record]}), encoding="utf-8")
    return path


def catalog_resolved(config, listing, path, model):
    # config/read reports requested values even when Codex silently clamps the
    # unknown-model fallback. model/list must also identify our exact catalog.
    models = listing.get("data") if isinstance(listing, dict) else None
    configured_path = config.get("model_catalog_json")
    return (
        isinstance(configured_path, str) and Path(configured_path) == path
        and config.get("model_context_window") == CARRIER_WINDOW
        and config.get("model_auto_compact_token_limit") == CARRIER_WINDOW
        and isinstance(models, list) and len(models) == 1 and isinstance(models[0], dict)
        and models[0].get("model") == model and models[0].get("id") == model
        and models[0].get("displayName") == CARRIER_DISPLAY_NAME
        and listing.get("nextCursor") is None
    )
