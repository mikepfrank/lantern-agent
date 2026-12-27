"""Select a chronological suffix of raw events for a single rolling request."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass


class RollingWindowError(ValueError):
    """The available history and budget cannot produce a valid rolling request."""


class RollingArchiveError(RollingWindowError):
    """A rolling input could not be verified against its registered native log."""

    code = "rolling_archive"


class RollingCapacityError(RollingWindowError):
    """A locally estimated request exceeds the rolling input allowance."""

    code = "rolling_input_limit"


class RollingToolFreeError(RollingWindowError):
    """The native client attempted a tool-free request in a rolling arm."""

    code = "rolling_tool_free"


class RollingNativeWindowError(RollingWindowError):
    """The active native turn did not report the pinned rolling window."""

    code = "rolling_native_window"


class StaleRollingCursor(RollingWindowError):
    """Another admission advanced this trial arm's persisted window."""


@dataclass(frozen=True)
class RollingUnit:
    """One raw event or indivisible call/result group inside a native turn."""

    key: str
    items: tuple[dict, ...]
    tokens: int
    turn_key: str | None = None


@dataclass(frozen=True)
class WindowSelection:
    units: tuple[RollingUnit, ...]
    history_tokens: int
    evicted_units: int | None
    evicted_items: int | None

    @property
    def oldest_key(self):
        return self.units[0].key


def group_turn(turn_key, entries):
    """Group (stable key, raw item, token cost) triples for one native turn.

    A group opens at a tool call and closes when its last outstanding result
    arrives. Parallel calls, steering messages, and intermediate reasoning
    stay in their exact original order. A user message alone does not start
    a new turn: the caller supplies the native turn identity.
    """
    if not isinstance(turn_key, str) or not turn_key:
        raise RollingWindowError("Expected a stable native turn key.")
    groups = []
    pending = set()
    seen = set()
    items = []
    tokens = 0
    for key, item, cost in entries:
        if not isinstance(key, str) or not key:
            raise RollingWindowError("Each rolling event needs a stable key.")
        if not isinstance(item, dict):
            raise RollingWindowError("Expected a raw protocol item.")
        if type(cost) is not int or cost <= 0:
            raise RollingWindowError("Each rolling event needs a positive token cost.")
        if not items:
            first = key
        items.append(item)
        tokens += cost
        kind = item.get("type")
        if kind in ("function_call", "function_call_output"):
            call_id = item.get("call_id")
            if not isinstance(call_id, str) or not call_id:
                raise RollingWindowError("A tool call or result is missing its call ID.")
            if kind == "function_call":
                if call_id in seen:
                    raise RollingWindowError("A tool call ID is duplicated in a turn.")
                seen.add(call_id)
                pending.add(call_id)
            elif call_id not in pending:
                raise RollingWindowError("A tool result has no matching open call in its turn.")
            else:
                pending.remove(call_id)
        if not pending:
            groups.append(RollingUnit(first, tuple(items), tokens, turn_key))
            items = []
            tokens = 0
    if pending:
        raise RollingWindowError("A tool call is missing its result in the same turn.")
    return tuple(groups)


def select_window(units, *, mode, window_tokens, output_reserve, pinned_tokens,
                  previous_oldest=None, batch_size=1, required_key=None, refill=False):
    """Keep a contiguous suffix of complete groups produced by group_turn.

    Pinned tokens include instructions, schemas, framing and other fixed
    inputs. The window and output reserve are in the same tokenizer's units.
    When costs are estimated, maximum fit is relative to those estimates.
    The newest group, and any suffix from an earlier required_key, must fit.
    Batched mode normally opens on a turn boundary. A one-time refill can
    retain the tail of an older turn. That opening then stays fixed until
    pressure advances it by a batch of turns, counting the partial turn as
    the first. The required turn always stays whole.
    The caller persists oldest_key per thread and mode. Evictions count
    groups and individual items removed since that cursor and are unknown
    on the first selection.
    """
    if mode not in ("max_fit", "batched"):
        raise RollingWindowError("Choose max_fit or batched rolling context.")
    if refill and mode != "batched":
        raise RollingWindowError("Only batched rolling context accepts a refill.")
    if type(window_tokens) is not int or window_tokens <= 0:
        raise RollingWindowError("A positive context-window token limit is required.")
    if type(output_reserve) is not int or output_reserve <= 0:
        raise RollingWindowError("A positive output token reserve is required.")
    if type(pinned_tokens) is not int or pinned_tokens < 0:
        raise RollingWindowError("Pinned input tokens must be a nonnegative integer.")
    if type(batch_size) is not int or batch_size <= 0:
        raise RollingWindowError("The rolling batch size must be a positive number of turns.")
    units = tuple(units)
    if not units:
        raise RollingWindowError("The current native turn is required.")

    positions = {}
    turn_starts = []
    seen_turns = set()
    last_turn = None
    for index, unit in enumerate(units):
        if not isinstance(unit.key, str) or not unit.key or unit.key in positions:
            raise RollingWindowError("Each rolling group needs a unique, stable key.")
        if not unit.items or type(unit.tokens) is not int or unit.tokens <= 0:
            raise RollingWindowError("Each rolling group needs raw items and a positive token cost.")
        positions[unit.key] = index
        turn = unit.key if unit.turn_key is None else unit.turn_key
        if not isinstance(turn, str) or not turn:
            raise RollingWindowError("Expected a stable native turn key.")
        if turn != last_turn:
            if turn in seen_turns:
                raise RollingWindowError("Groups from the same native turn must be contiguous.")
            seen_turns.add(turn)
            turn_starts.append(index)
            last_turn = turn
    previous = positions.get(previous_oldest)
    if previous_oldest is not None and previous is None:
        raise RollingWindowError("The saved rolling cursor is absent from the supplied history.")

    budget = window_tokens - output_reserve - pinned_tokens
    if required_key is not None and required_key not in positions:
        raise RollingWindowError("The required rolling group is absent from the supplied history.")
    required = positions[required_key] if required_key is not None else len(units) - 1
    start = len(units)
    retained_tokens = 0
    while start > 0 and retained_tokens + units[start - 1].tokens <= budget:
        start -= 1
        retained_tokens += units[start].tokens
    if mode == "batched":
        required_turn = bisect_right(turn_starts, required) - 1
        required = turn_starts[required_turn]
        if previous is not None and previous > required:
            raise RollingWindowError("The saved batched cursor must precede or identify the first group of the required turn.")
        if not refill and start <= required:
            if previous is not None and start <= previous:
                start = previous
            else:
                earliest_turn = bisect_left(turn_starts, start)
                if previous is not None:
                    prior_turn = bisect_right(turn_starts, previous) - 1
                    needed = earliest_turn - prior_turn
                    steps = (needed + batch_size - 1) // batch_size
                    earliest_turn = min(prior_turn + steps * batch_size, required_turn)
                start = turn_starts[earliest_turn]
    if start > required:
        needed = sum(unit.tokens for unit in units[required:])
        raise RollingCapacityError(
            f"Rolling context limit reached. The required history is estimated at {needed:,} tokens. "
            f"{max(0, budget):,} are available in the {window_tokens:,}-token window after "
            f"{pinned_tokens:,} for fixed input and {output_reserve:,} reserved for output.")

    retained = units[start:]
    evicted = units[previous:start] if previous is not None else None
    return WindowSelection(retained, sum(unit.tokens for unit in retained),
                           len(evicted) if evicted is not None else None,
                           sum(len(unit.items) for unit in evicted) if evicted is not None else None)
