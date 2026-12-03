"""Context-fill denominators: the autocompaction window and the model's full window.

The web context ring shows how close a session is to being auto-compacted, so its
default denominator is the *compaction window* (the token count at which the
harness compacts), not the model's maximum window. Harnesses rarely report their
exact threshold, so it is derived here, in precedence order:

1. A configured absolute cap (``autocompact_tokens`` / ``OMNIGENT_AUTOCOMPACT_TOKENS``),
   clamped to the model window.
2. ``window * ratio``, where the ratio comes from ``OMNIGENT_COMPACTION_WINDOW_RATIO``
   or the ``compaction_window_ratio`` server-config key, else
   :data:`DEFAULT_COMPACTION_WINDOW_RATIO`.

The model's full window always travels alongside, so a client can show both.
"""

from __future__ import annotations

import logging
import math

_logger = logging.getLogger(__name__)

COMPACTION_WINDOW_RATIO_ENV_VAR = "OMNIGENT_COMPACTION_WINDOW_RATIO"
COMPACTION_WINDOW_RATIO_KEY = "compaction_window_ratio"

#: Matches the runtime's own proactive-compaction trigger (``runtime.compaction``).
DEFAULT_COMPACTION_WINDOW_RATIO: float = 0.8

#: Gemini family context size, used when no catalog entry resolves an agy display name.
GEMINI_FALLBACK_CONTEXT_WINDOW: int = 1_000_000


def parse_compaction_window_ratio(raw: object, *, source: str) -> float | None:
    """Validate a ratio in ``(0, 1]``; invalid values log a warning and yield ``None``.

    :param raw: Candidate from env or YAML, e.g. ``"0.9"`` or ``0.9``.
    :param source: Origin used in the warning.
    :returns: The ratio, or ``None`` when unset or invalid.
    """
    if raw is None or isinstance(raw, bool):
        if raw is not None:
            _logger.warning("%s must be a number in (0, 1], got %r - ignoring", source, raw)
        return None
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            value = float(raw.strip())
        except ValueError:
            _logger.warning("%s must be a number in (0, 1], got %r - ignoring", source, raw)
            return None
    elif isinstance(raw, (int, float)):
        value = float(raw)
    else:
        _logger.warning("%s must be a number in (0, 1], got %r - ignoring", source, raw)
        return None
    if not math.isfinite(value) or value <= 0 or value > 1:
        _logger.warning("%s must be in (0, 1], got %r - ignoring", source, raw)
        return None
    return value


def compute_compaction_window(
    context_window: int | None,
    *,
    autocompact_tokens: int | None = None,
    ratio: float | None = None,
) -> int | None:
    """Return the token count at which a session auto-compacts.

    :param context_window: The model's full window, e.g. ``1_000_000``; ``None`` or
        ``<= 0`` yields ``None``.
    :param autocompact_tokens: Configured absolute cap, e.g. ``150_000``. Wins over ``ratio``
        and is clamped to ``context_window``.
    :param ratio: Fraction of the window, e.g. ``0.8``; defaults to
        :data:`DEFAULT_COMPACTION_WINDOW_RATIO`.
    :returns: Compaction window in tokens (at least 1), or ``None`` when the window is unknown.
    """
    if context_window is None or context_window <= 0:
        return None
    if autocompact_tokens is not None and autocompact_tokens > 0:
        return min(autocompact_tokens, context_window)
    effective = DEFAULT_COMPACTION_WINDOW_RATIO if ratio is None else ratio
    return max(1, min(context_window, int(context_window * effective)))


def fallback_context_window(model: str | None) -> int | None:
    """Best-effort window for a native-harness model name, or ``None`` when unknown.

    Tries the shared catalog first; agy reports Gemini display names (e.g.
    ``"Gemini 3.1 Pro (High)"``) that rarely match it, so the Gemini family falls
    back to :data:`GEMINI_FALLBACK_CONTEXT_WINDOW`.

    :param model: Reported model name, e.g. ``"gemini-3-pro"``.
    """
    if not model:
        return None
    from omnigent.llms.context_window import find_model_context_window

    try:
        found = find_model_context_window(model)
    except Exception:  # noqa: BLE001 - best-effort lookup
        found = None
    if found is not None and found > 0:
        return found
    if "gemini" in model.lower():
        return GEMINI_FALLBACK_CONTEXT_WINDOW
    return None
