#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["apprise==2.4.0"]
# ///
"""notify-owner: a short push to the owner's phone, through an Apprise config file.

    notify_owner.py send --title <text> [--link <url>] [--urgency normal|urgent] [--non-blocking]
    notify_owner.py setup

The channel URL and its token live only in a 0600 Apprise config file (``--config``, else
``$NOTIFY_OWNER_CONFIG``, else ``~/.config/notify-owner/apprise.yml``), so neither reaches argv,
output or shell history. A push holds a title and an optional link, nothing else.

``setup`` is for the owner at a terminal: it reads the write-only publisher token from a hidden
prompt, writes the file, and succeeds only once the owner says the test push arrived.

Exit codes: 0 sent (or failed under ``--non-blocking``); 1 not sent, or setup not confirmed;
2 refused input or usage.
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import stat
import sys
import tempfile
import warnings
from pathlib import Path
from urllib.parse import quote, urlsplit

MAX_TITLE = 120
MAX_LINK = 500
SECRET = re.compile(
    r"(ntfys?://\S*"
    r"|[a-z][a-z0-9+.-]*://[^/\s?#]*@\S*"
    r"|\b(?:tk_|ghp_|github_pat_|sk-|xox[a-z]-|AKIA)[A-Za-z0-9_-]{8,}"
    r"|\b(?:bearer|token|password|passwd|secret|api_?key)\s*[=:\s]\s*[A-Za-z0-9._~+/-]{8,}=*"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY)",
    re.IGNORECASE,
)


class Refused(Exception):
    """A reason safe to print: it never quotes the input or the config."""


def redact(text: str) -> str:
    return SECRET.sub("[redacted]", text)


def split(url: str):
    try:
        return urlsplit(url)
    except ValueError:  # such as an unclosed IPv6 bracket
        raise Refused("that is not a valid URL") from None


def config_path(explicit: str | None = None) -> Path:
    chosen = explicit or os.environ.get("NOTIFY_OWNER_CONFIG")
    return Path(chosen or "~/.config/notify-owner/apprise.yml").expanduser()


def check_payload(title: str, link: str | None) -> None:
    if not title.strip() or len(title) > MAX_TITLE or not title.isprintable():
        raise Refused(f"the title must be one line of 1 to {MAX_TITLE} characters")
    if SECRET.search(title):
        raise Refused("the title looks like it holds a secret")
    if link is None:
        return
    parts = split(link)
    if len(link) > MAX_LINK or parts.scheme not in ("http", "https") or not parts.netloc:
        raise Refused(f"the link must be an http(s) URL of at most {MAX_LINK} characters")
    if not link.isprintable() or " " in link or SECRET.search(link):
        raise Refused("the link holds a login, a secret or whitespace")


def apprise_transport(path: Path, title: str, body: str, urgent: bool) -> bool:
    """Send through the services the config file names. Tests pass their own transport."""
    import apprise

    # Apprise's own log lines can quote a URL or, at debug, the Authorization header.
    logger = logging.getLogger("apprise")
    logger.handlers = [logging.NullHandler()]
    logger.propagate = False
    logger.setLevel(logging.CRITICAL + 1)
    config = apprise.AppriseConfig()
    config.add(str(path))
    services = apprise.Apprise()
    services.add(config)
    loaded = list(services)
    if not loaded:
        raise Refused("the config file names no usable service")
    if urgent:
        for service in loaded:
            if getattr(service, "secure_protocol", None) == "ntfys":
                service.priority = "max"
    return bool(services.notify(title=title, body=body))


def send(
    path: Path, title: str, link: str | None, urgent: bool, transport=apprise_transport
) -> str | None:
    """Send one push; return None, or why it was not sent in words safe to log."""
    try:
        mode = path.stat().st_mode
    except OSError:
        return "no readable config file: run `notify-owner setup`"
    if not stat.S_ISREG(mode) or mode & 0o077:
        return "the config file must be a regular file with mode 0600"
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            sent = transport(path, title, link or title, urgent)
    except Refused as error:
        return str(error)
    except Exception as error:  # noqa: BLE001 - its message may quote the URL, so keep the type
        return f"delivery raised {type(error).__name__}"
    return None if sent else "the service did not accept the push"


def write_config(path: Path, url: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    text = f"urls:\n  - {json.dumps(url)}\n" if path.suffix in (".yml", ".yaml") else f"{url}\n"
    # mkstemp creates the file 0600, so the token is never readable by others, even briefly
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".notify-owner-")
    try:
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as file:
            file.write(text)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def read_token() -> str:
    # Without a terminal getpass falls back to echoing what is typed: refuse instead.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        try:
            return getpass.getpass("Publisher write-only token (hidden): ").strip()
        except getpass.GetPassWarning:
            raise Refused("no terminal to hide the token on: run setup yourself") from None


def confirmed(question: str, ask) -> bool:
    return ask(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def setup(path: Path, ask=input, secret=read_token, transport=apprise_transport) -> int:
    server = ask("ntfy server URL (https://host[:port]): ").strip().rstrip("/")
    server = server if "://" in server else f"https://{server}"
    parts = split(server)
    host = parts.hostname or ""
    if parts.scheme != "https" or not host or "@" in parts.netloc or parts.path or parts.query:
        raise Refused("the server must be https://host[:port], with no login or path")
    if host == "ntfy.sh" or host.endswith(".ntfy.sh"):
        raise Refused("ntfy.sh is a third-party relay: use your own server")
    topic = ask("Topic [owner]: ").strip() or "owner"
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
        raise Refused("a topic is 1 to 64 letters, digits, - or _")
    token = secret()
    if not token or not token.isprintable() or " " in token:
        raise Refused("the token is empty or holds whitespace")
    write_config(
        path,
        f"ntfys://{quote(token, safe='')}@{parts.netloc}/{topic}?auth=token&mode=private&cto=5&rto=5",
    )
    print(f"Wrote {path} (mode 0600).")
    print(
        "\nOn the phone, with Tailscale on:\n"
        "  1. Install the ntfy app (F-Droid or Play Store).\n"
        f"  2. Add the server {server}.\n"
        "  3. Log in there with your read-only account. Type that login on the phone only:\n"
        "     not here, and not to an agent.\n"
        f"  4. Subscribe to the topic {topic}.\n"
        "  5. Turn on Instant delivery for it.\n"
    )
    if not confirmed("Is the phone ready?", ask):
        print("Stopped before the test push. Run setup again once the phone is ready.")
        return 1
    failure = send(path, "notify-owner test push", None, False, transport)
    if failure:
        print(f"Test push failed: {failure}", file=sys.stderr)
        return 1
    if not confirmed("Did the test push arrive on the phone?", ask):
        print("Setup is not done: the test push did not arrive.", file=sys.stderr)
        return 1
    print("Setup done.")
    return 0


class Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse quotes what it rejects, which may be a token typed by mistake
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: refused: bad arguments (see --help)\n")


def parse(argv: list[str] | None) -> argparse.Namespace:
    parser = Parser(prog="notify-owner", allow_abbrev=False, description=__doc__.split("\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    sending = commands.add_parser("send", allow_abbrev=False, help="push a title and a link")
    sending.add_argument("--title", required=True)
    sending.add_argument("--link", "--url", dest="link")
    sending.add_argument("--urgency", choices=("normal", "urgent"), default="normal")
    sending.add_argument("--non-blocking", action="store_true", help="exit 0 if delivery fails")
    setting = commands.add_parser("setup", allow_abbrev=False, help="configure and test, by hand")
    for command in (sending, setting):
        command.add_argument("--config", help="Apprise config file, mode 0600")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse(argv)
    path = config_path(args.config)
    try:
        if args.command == "setup":
            return setup(path)
        check_payload(args.title, args.link)
    except Refused as error:
        print(f"notify-owner: refused: {error}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        print("\nnotify-owner: setup stopped, not confirmed", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"notify-owner: could not write the config: {type(error).__name__}", file=sys.stderr)
        return 1
    failure = send(path, args.title, args.link, args.urgency == "urgent")
    if not failure:
        return 0
    print(redact(f"notify-owner: not sent: {failure}"), file=sys.stderr)
    return 0 if args.non_blocking else 1


if __name__ == "__main__":
    sys.exit(main())
