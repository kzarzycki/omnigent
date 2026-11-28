"""Helpers for placing Omnigent's flags in a native CLI's launch args."""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from typing import Literal


def insert_before_separator(args: Sequence[str], extra: Sequence[str]) -> list[str]:
    """
    Insert ``extra`` before the first ``--``, which the CLIs read as the start of prompt text.

    :param args: Launch args, possibly containing a ``--`` separator.
    :param extra: Flags to place ahead of the separator (or at the end without one).
    :returns: The combined args.
    """
    split = args.index("--") if "--" in args else len(args)
    return [*args[:split], *extra, *args[split:]]


def args_before_separator(args: Sequence[str]) -> Sequence[str]:
    """
    Return the args before the first ``--``; the rest is prompt text, not flags.

    :param args: Launch args, possibly containing a ``--`` separator.
    :returns: The leading args up to (excluding) the separator.
    """
    return args[: args.index("--")] if "--" in args else args


def has_flag_before_separator(args: Sequence[str], flag: str) -> bool:
    """
    Return whether ``flag`` (as ``flag`` or ``flag=value``) appears before the first ``--``.

    :param args: Launch args, possibly containing a ``--`` separator.
    :param flag: Long flag name, e.g. ``"--model"``.
    :returns: ``True`` when Omnigent-visible args already carry the flag.
    """
    return any(arg == flag or arg.startswith(f"{flag}=") for arg in args_before_separator(args))


def with_default_flag_value(args: Sequence[str], flag: str, value: str) -> list[str]:
    """
    Add ``flag value`` before any ``--`` unless the caller already passed ``flag`` there.

    :param args: Launch args, e.g. ``["--", "fix the bug"]``.
    :param flag: Long flag name, e.g. ``"--model"``.
    :param value: Default value, e.g. ``"sonnet"``.
    :returns: The args with the default inserted ahead of the separator when absent.
    """
    if has_flag_before_separator(args, flag):
        return list(args)
    return insert_before_separator(args, (flag, value))


def without_flags_before_separator(
    args: Sequence[str],
    flags: Collection[str],
    *,
    value_may_be_flag: bool = True,
    on_drop: Callable[[str, Literal["flag", "value", "inline"]], None] | None = None,
) -> list[str]:
    """
    Drop ``flags`` (and their values) before the first ``--``; keep the rest as given.

    :param args: Launch args, possibly containing a ``--`` separator.
    :param flags: Flag names to drop, e.g. ``("--resume", "-r")``. Both ``flag value``
        and ``flag=value`` forms are dropped.
    :param value_may_be_flag: When ``False``, a token after a bare flag that starts
        with ``-`` is re-checked against ``flags`` (so a repeated dropped flag is
        removed). Otherwise it is kept as a value.
    :param on_drop: Called with each dropped token and its kind: ``"flag"`` (bare flag),
        ``"value"`` (the token after it) or ``"inline"`` (a ``flag=value`` token).
    :returns: The args without the flags ahead of the separator.
    """
    options = args_before_separator(args)
    inline_prefixes = tuple(f"{flag}=" for flag in flags)
    kept: list[str] = []
    expect_value = False
    for arg in options:
        if expect_value:
            expect_value = False
            if value_may_be_flag or not arg.startswith("-"):
                if on_drop is not None:
                    on_drop(arg, "value")
                continue
            # value_may_be_flag=False and arg looks like a flag: re-check inline/bare
            # but do not set expect_value for a bare flag found in value position
            if arg.startswith(inline_prefixes):
                if on_drop is not None:
                    on_drop(arg, "inline")
                continue
            if arg in flags:
                if on_drop is not None:
                    on_drop(arg, "flag")
                continue
            # Not a flag we're dropping: keep it
            kept.append(arg)
            continue
        if arg in flags:
            expect_value = True
            if on_drop is not None:
                on_drop(arg, "flag")
            continue
        if arg.startswith(inline_prefixes):
            if on_drop is not None:
                on_drop(arg, "inline")
            continue
        kept.append(arg)
    return [*kept, *args[len(options) :]]
