"""Offline comparison of rolling windows at the openings of recorded native turns."""

from .context_measurement import _canonical_bytes, _text_shape
from .rolling_history import iter_rollout_turns
from .rolling_window import group_turn, select_window


def _estimated_tokens(item, image_tokens):
    text, images, opaque = _text_shape(item)
    if opaque:
        # Native reasoning can be opaque. Count its stored representation for
        # this projection; only a provider receipt can establish its charge.
        text = {**text, "encrypted_content": item["encrypted_content"]}
    return (len(_canonical_bytes(text)) + 3) // 4 + images * image_tokens


def replay_windows(path, thread_id, *, window_tokens, output_reserve, pinned_tokens,
                   image_tokens, batch_size, details=False):
    """Use the same evidence cutoff and size estimates in both arms.

    Each sample ends with the turn's leading user input, before its first
    generated item. Completed calls later in that turn become eligible only
    at subsequent turns. This does not simulate tool-continuation dispatches.
    """
    if any(type(v) is not int or v <= 0 for v in (window_tokens, output_reserve, image_tokens, batch_size)):
        raise ValueError("Window, output, per-image estimate and batch size must be positive integers.")
    if type(pinned_tokens) is not int or pinned_tokens < 0 or window_tokens <= pinned_tokens + output_reserve:
        raise ValueError("The selected budgets leave no room for history.")
    summaries = {mode: {"sampled_openings": 0, "opening_changes": 0, "last": None}
                 for mode in ("max_fit", "batched")}
    history = []
    previous = {}
    skipped = 0
    openings = []
    for turn in iter_rollout_turns(path, thread_id):
        groups = group_turn(turn.key, (
            (f"{turn.key}/{index}", item, _estimated_tokens(item, image_tokens))
            for index, item in enumerate(turn.items, 1)))
        # A turn can include multiple user messages before generation. Keep
        # the complete input that triggered this opening in both comparisons.
        leading = 0
        for group in groups:
            if not all(item.get("role") == "user" and item.get("type") == "message" for item in group.items):
                break
            leading += 1
        if not leading:
            skipped += 1
        else:
            candidates = history + list(groups[:leading])
            sample = {"turn": turn.key}
            for mode, summary in summaries.items():
                prior = previous.get(mode)
                window = select_window(candidates, mode=mode, window_tokens=window_tokens,
                                       output_reserve=output_reserve, pinned_tokens=pinned_tokens,
                                       previous_oldest=prior.oldest_key if prior else None,
                                       batch_size=batch_size, required_key=groups[0].key)
                keys = {unit.key for unit in window.units}
                evicted = (sum(len(unit.items) for unit in prior.units if unit.key not in keys)
                           if prior else None)
                row = {"oldest": window.oldest_key, "history_tokens_estimate": window.history_tokens,
                       "retained_items": sum(len(unit.items) for unit in window.units),
                       "previously_visible_items_evicted": evicted}
                summary["sampled_openings"] += 1
                if prior and window.oldest_key != prior.oldest_key:
                    summary["opening_changes"] += 1
                summary["last"] = row
                previous[mode] = window
                sample[mode] = row
            if details:
                openings.append(sample)
        history.extend(groups)
    report = {"window_tokens": window_tokens, "output_reserve": output_reserve,
              "pinned_tokens": pinned_tokens, "tokens_per_image_estimate": image_tokens,
              "batch_size": batch_size, "sealed_turns_without_leading_user_input": skipped,
              "modes": summaries,
              "basis": "One projection per sealed turn with leading user input. Sizes estimate one token per "
                       "four bytes of serialized original items, including stored opaque reasoning, plus the "
                       "specified image allowance. The harness allowance is supplied separately. Opening changes "
                       "describe selected history; cache use, provider token counts and costs require receipts."}
    if details:
        report["openings"] = openings
    return report
