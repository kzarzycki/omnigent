"""Built-in catalog of command templates one lasting ``osudo`` grant may cover.

A template grant signs a ``template_id`` instead of one exact ``argv``. The catalog ships inside
the root-owned gate runtime, so ``verify_sudo_grant_offline`` checks the command against its own
copy and trusts nothing but the id from the server. The server imports the same module to decide
which cards may offer a template.

Matching is an allowlist over the resolved ``argv``: an option, value or argument a template does
not name is refused, abbreviated GNU options and a bare ``--`` included. A template's id is signed
into live grants, so widening what a template accepts needs a new id (``@2``), never an edit.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from re import Pattern

from omnigent.host.osudo.constants import INTERPRETER_BASENAMES, LINUX_SECURE_PATH

TEMPLATE_PATTERN_PREFIX = "template:"
TEMPLATE_DURATIONS: tuple[str, ...] = ("1h", "until_revoked")

# Programs whose arguments name another program to run (interpreters are in INTERPRETER_BASENAMES).
_EXEC_WRAPPER_BASENAMES: frozenset[str] = frozenset(
    {
        "busybox",
        "chroot",
        "doas",
        "flock",
        "ionice",
        "nice",
        "nohup",
        "nsenter",
        "parallel",
        "runuser",
        "script",
        "setpriv",
        "setsid",
        "ssh",
        "stdbuf",
        "strace",
        "su",
        "sudo",
        "systemd-run",
        "taskset",
        "timeout",
        "toybox",
        "unshare",
        "watch",
        "xargs",
    }
)
_VERSIONED_INTERPRETER_RE = re.compile(r"(?:python|perl|ruby|node|nodejs|php|lua|tclsh)[0-9.]*")
_FIND_EXEC_ACTIONS: frozenset[str] = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def is_interpreter_or_wrapper(executable: str) -> bool:
    """Whether *executable* runs code or another program named by its arguments."""
    base = os.path.basename(executable).lower()
    return (
        base in INTERPRETER_BASENAMES
        or base in _EXEC_WRAPPER_BASENAMES
        or _VERSIONED_INTERPRETER_RE.fullmatch(base) is not None
    )


def requires_one_shot(argv: Sequence[str]) -> bool:
    """Whether *argv* may only ever run on an exact, single-use grant."""
    if is_interpreter_or_wrapper(argv[0]):
        return True
    return os.path.basename(argv[0]) == "find" and any(a in _FIND_EXEC_ACTIONS for a in argv[1:])


class TemplateMismatchError(ValueError):
    """Raised when an ``argv`` falls outside a template."""


@dataclass(frozen=True)
class Option:
    """How one spelled option takes its value.

    :param value: What the whole value must match; ``None`` for a switch, which takes no value.
    :param optional: The value may be left out.
    :param separate: The value may be the next argument, not only attached (``--opt=value``).
    """

    value: Pattern[str] | None = None
    optional: bool = False
    separate: bool = True


@dataclass(frozen=True)
class CommandTemplate:
    """One command shape: an executable, its fixed subcommand, and the options it may take."""

    template_id: str
    label: str
    description: str
    executable: str
    options: Mapping[str, Option]
    ignore_cwd: bool
    subcommand: tuple[str, ...] = ()
    required: frozenset[str] = frozenset()
    forbidden: frozenset[str] = frozenset()
    argument: Pattern[str] | None = None
    env: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if is_interpreter_or_wrapper(self.executable) or self.executable == "find":
            raise ValueError(f"{self.executable!r} can run other programs: never a template")
        if self.forbidden & set(self.options):
            raise ValueError(f"{self.template_id}: an option is both allowed and forbidden")

    @property
    def target_pattern(self) -> str:
        """What a grant for this template carries as its ``tgt`` claim."""
        return TEMPLATE_PATTERN_PREFIX + self.template_id

    def summary(self) -> dict[str, str]:
        """What the owner reads before approving this template, and beside its live grants."""
        where = "from any directory" if self.ignore_cwd else "from this directory only"
        return {"label": self.label, "description": f"{self.description}; {where}"}

    def check_argv(self, argv: Sequence[str]) -> None:
        """Raise :class:`TemplateMismatchError` unless every element of *argv* is allowed."""
        directory, base = os.path.split(argv[0])
        if base != self.executable or directory not in LINUX_SECURE_PATH.split(":"):
            raise TemplateMismatchError(f"{argv[0]!r} is not the template's executable")
        start = 1 + len(self.subcommand)
        if tuple(argv[1:start]) != self.subcommand:
            raise TemplateMismatchError(f"subcommand is not {' '.join(self.subcommand)!r}")

        rest = list(argv[start:])
        seen: set[str] = set()
        while rest:
            token = rest.pop(0)
            if token.startswith("--"):
                name, equals, attached = token.partition("=")
                self._take_option(name, attached if equals else None, rest)
                seen.add(name)
            elif token.startswith("-"):
                letters = token[1:]
                while True:
                    name, letters = "-" + letters[:1], letters[1:]
                    seen.add(name)
                    if self._option(name).value is not None:
                        self._take_option(name, letters or None, rest)
                        break
                    if not letters:
                        break
            elif self.argument is None or not self.argument.fullmatch(token):
                raise TemplateMismatchError(f"argument {token!r} is not allowed")
        missing = self.required - seen
        if missing:
            raise TemplateMismatchError(f"required option {', '.join(sorted(missing))} is missing")

    def _option(self, name: str) -> Option:
        if name in self.forbidden or any(
            name.startswith(entry[:-1]) for entry in self.forbidden if entry.endswith("*")
        ):
            raise TemplateMismatchError(f"option {name!r} is forbidden")
        option = self.options.get(name)
        if option is None:
            raise TemplateMismatchError(f"option {name!r} is not allowed")
        return option

    def _take_option(self, name: str, attached: str | None, rest: list[str]) -> None:
        """Check *name*'s value, removing it from the front of *rest* when it is separate."""
        option = self._option(name)
        value = attached
        if option.value is None:
            if attached is not None:
                raise TemplateMismatchError(f"option {name!r} takes no value")
            return
        if value is None and option.optional:
            # As systemd does: the next argument is the value only if it reads as one.
            if option.separate and rest and option.value.fullmatch(rest[0]):
                rest.pop(0)
            return
        if value is None:
            if not rest:
                raise TemplateMismatchError(f"option {name!r} needs a value")
            value = rest.pop(0)
        if not option.value.fullmatch(value):
            raise TemplateMismatchError(f"value {value!r} is not allowed for option {name!r}")


def _options(spec: Mapping[str, Option]) -> dict[str, Option]:
    """Expand ``"-a --all"`` keys into one entry per spelling."""
    return {name: option for names, option in spec.items() for name in names.split()}


_SWITCH = Option()
_COUNT = Option(re.compile(r"[0-9]{1,9}"))
# No control characters, and no leading "-" or "=" that a CLI could read another way than we do.
_TEXT = Option(re.compile(r"[^-=\x00-\x1f\x7f-\x9f][^\x00-\x1f\x7f-\x9f]{0,255}"))
_WORD = Option(re.compile(r"[A-Za-z0-9][A-Za-z0-9_.,-]{0,127}"))
_BLOCK_SIZE = Option(re.compile(r"[0-9]{1,9}(?:[KMGTPEZY](?:i?B)?)?|[KMGTPEZY](?:i?B)?"))
_ABSOLUTE_PATH = re.compile(r"/[^\x00-\x1f\x7f-\x9f]*")
_UNIT_RE = r"[A-Za-z0-9][A-Za-z0-9@:_.\\-]{0,255}"
_JOURNAL_LINES = Option(re.compile(r"\+?[0-9]{1,9}|all"), optional=True)
_JOURNAL_OUTPUT = Option(
    re.compile(
        r"short(?:-(?:full|iso|iso-precise|precise|monotonic|delta|unix))?"
        r"|verbose|export|json(?:-(?:pretty|sse|seq))?|cat|with-unit"
    )
)
_JOURNAL_TIME = Option(re.compile(r"(?:[-+][0-9]|[A-Za-z0-9@])[A-Za-z0-9:+., -]{0,63}"))
_LEVEL = r"(?:[0-7]|emerg|alert|crit|err|warning|notice|info|debug)"
# Age only: a Go duration, a Unix time, or a date.
_UNTIL = Option(
    re.compile(
        r"until=(?:(?:[0-9]+(?:\.[0-9]+)?(?:h|m|s|ms))+"
        r"|[0-9]{1,12}"
        r"|[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?(?:Z|[+-][0-9]{2}:[0-9]{2})?)?)"
    )
)
# systemd pages through less on a terminal, and less can start a shell. This env, set by the gate
# after it verified the grant, turns the pager off whether or not the caller passed --no-pager.
_NO_PAGER_ENV = {"SYSTEMD_PAGER": "cat"}


def _docker(
    subcommand: str,
    description: str,
    options: Mapping[str, Option],
    *,
    required: frozenset[str] = frozenset(),
    forbidden: frozenset[str] = frozenset(),
) -> CommandTemplate:
    return CommandTemplate(
        template_id=f"docker-{subcommand.replace(' ', '-')}@1",
        label=f"docker {subcommand}",
        description=description,
        executable="docker",
        subcommand=tuple(subcommand.split()),
        options=_options(options),
        required=required,
        forbidden=forbidden,
        ignore_cwd=True,
    )


def _docker_prune(kind: str, description: str) -> CommandTemplate:
    return _docker(
        f"{kind} prune",
        description,
        {"-f --force": _SWITCH, "--filter": _UNTIL},
        forbidden=frozenset({"-a", "--all", "--volumes"}),
    )


_CATALOG: tuple[CommandTemplate, ...] = (
    _docker(
        "ps",
        "List containers, with any display or filter option",
        {
            "-a --all -l --latest -q --quiet -s --size --no-trunc": _SWITCH,
            "-n --last": _COUNT,
            "-f --filter --format": _TEXT,
        },
    ),
    _docker(
        "system df",
        "Show Docker disk usage, with any display option",
        {"-v --verbose": _SWITCH, "--format": _TEXT},
    ),
    _docker(
        "images",
        "List images, with any display or filter option",
        {
            "-a --all -q --quiet --digests --no-trunc": _SWITCH,
            "-f --filter --format": _TEXT,
        },
    ),
    _docker(
        "stats",
        "Show one snapshot of container resource usage",
        {"-a --all --no-stream --no-trunc": _SWITCH, "--format": _TEXT},
        required=frozenset({"--no-stream"}),
    ),
    _docker_prune(
        "builder", "Delete unused build cache, optionally by age; never --all or --volumes"
    ),
    _docker_prune("image", "Delete dangling images, optionally by age; never --all or --volumes"),
    _docker_prune(
        "system",
        "Delete stopped containers, unused networks, dangling images and unused build cache, "
        "optionally by age; never --all or --volumes",
    ),
    CommandTemplate(
        template_id="df@1",
        label="df",
        description="Show free disk space, with any display option and absolute paths",
        executable="df",
        options=_options(
            {
                "-a --all -h --human-readable -H --si -i --inodes -k -l --local": _SWITCH,
                "-P --portability -T --print-type --total": _SWITCH,
                "-B --block-size": _BLOCK_SIZE,
                "-t --type -x --exclude-type": _WORD,
                "--output": Option(_WORD.value, optional=True, separate=False),
            }
        ),
        argument=_ABSOLUTE_PATH,
        ignore_cwd=True,
    ),
    CommandTemplate(
        template_id="du@1",
        label="du",
        description="Measure disk usage of any absolute path, or of this working directory",
        executable="du",
        options=_options(
            {
                "-a --all -b --bytes -c --total -h --human-readable -k -m": _SWITCH,
                "-s --summarize -x --one-file-system --apparent-size --si": _SWITCH,
                "-d --max-depth": _COUNT,
                "-B --block-size": _BLOCK_SIZE,
            }
        ),
        # These read a file of names or patterns and echo its lines in errors.
        forbidden=frozenset({"--files0-from", "-X", "--exclude-from"}),
        argument=_ABSOLUTE_PATH,
        ignore_cwd=False,
    ),
    CommandTemplate(
        template_id="systemctl-status@1",
        label="systemctl status",
        description="Show the status and recent log lines of any unit",
        executable="systemctl",
        subcommand=("status",),
        options=_options(
            {
                "-a --all -l --full --no-pager --plain": _SWITCH,
                "-n --lines": _COUNT,
                "-o --output": _JOURNAL_OUTPUT,
            }
        ),
        forbidden=frozenset({"-H", "--host", "-M", "--machine", "--root", "--image"}),
        argument=re.compile(_UNIT_RE),
        ignore_cwd=True,
        env=_NO_PAGER_ENV,
    ),
    CommandTemplate(
        template_id="journalctl@1",
        label="journalctl",
        description="Read the system log of any unit, time range or priority",
        executable="journalctl",
        options=_options(
            {
                "-a --all -k --dmesg -q --quiet -r --reverse": _SWITCH,
                "--no-pager --system --user --utc": _SWITCH,
                "-u --unit --user-unit": Option(re.compile(_UNIT_RE)),
                "-n --lines": _JOURNAL_LINES,
                "-S --since -U --until": _JOURNAL_TIME,
                "-p --priority": Option(re.compile(rf"{_LEVEL}(?:\.\.{_LEVEL})?")),
                "-o --output": _JOURNAL_OUTPUT,
                "-b --boot": Option(re.compile(r"[-+]?[0-9]{1,6}|[0-9a-f]{32}|all"), True),
            }
        ),
        forbidden=frozenset({"--vacuum-*", "--rotate", "--flush", "--relinquish-var"}),
        ignore_cwd=True,
        env=_NO_PAGER_ENV,
    ),
)

COMMAND_TEMPLATES: dict[str, CommandTemplate] = {t.template_id: t for t in _CATALOG}


def match_template(argv: Sequence[str]) -> CommandTemplate | None:
    """The one catalog template covering *argv*, if any."""
    for template in _CATALOG:
        try:
            template.check_argv(argv)
        except TemplateMismatchError:
            continue
        return template
    return None
