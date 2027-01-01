"""The asks `factory.py` shows: which store holds them, reading it, and closing those that are over.

One store per setup, as the gatekeeper's `ask.py` picks it: the installed adapter's where it claims the setup's
folder (there the open question cards, already read with the sessions), else each dashboard repo's GitHub store,
read through `ask.py list --repo` in a process of its own."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import _installed

FIRST_WAIT, LONGEST_WAIT = 60, 300  # seconds between done checks: doubled while nothing closes
CARDS, GITHUB = "cards", "github"
ADAPTER = "ask_store_adapter.py"


def script(skill: str, name: str) -> Path | None:
    folder = _installed.found(skill)
    path = folder / name if folder else None
    return path if path and path.is_file() else None


def adapter_path() -> Path | None:
    return script("omnigent-agents", ADAPTER)


def adapter() -> ModuleType:
    """The installed store adapter, loaded once."""
    name = "factory_ask_adapter"
    if name not in sys.modules:
        path = adapter_path()
        if path is None:
            raise RuntimeError("the omnigent-agents skill ships no ask store adapter: update it")
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def store(home: Path) -> str:
    """CARDS where the adapter holds the setup's asks, else GITHUB; a failure to say is raised, since reading the
    other store would show a wrong count as the truth."""
    path = adapter_path()
    if path is None:
        return GITHUB
    said = subprocess.run(
        [sys.executable, str(path), "selected"],
        cwd=home,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if said.returncode in (0, 10):
        return CARDS if said.returncode == 0 else GITHUB
    raise RuntimeError(f"the ask store is unknown: {said.stderr.strip()[-200:]}")


class Backoff:
    """When each key's done checks are next due: 60 s, doubling to 5 min, at once again when its asks change."""

    def __init__(self) -> None:
        self.held: dict[str, tuple[float, int, tuple]] = {}

    def due(self, key: str, asks: tuple, now: float) -> bool:
        at, _, seen = self.held.get(key, (0.0, 0, ()))
        return now >= at or asks != seen

    def ran(self, key: str, asks: tuple, now: float, closed: bool) -> None:
        _, wait, seen = self.held.get(key, (0.0, 0, ()))
        fresh = closed or asks != seen or not wait
        wait = FIRST_WAIT if fresh else min(wait * 2, LONGEST_WAIT)
        self.held[key] = (now + wait, wait, asks)


BACKOFF = Backoff()


def card_asks(cards: list[dict], og, now: float, reconcile: bool) -> tuple[list[dict], set[str]]:
    """(open asks, ids closed now) from the collected cards: each card's `record`, an ancestor's copy once."""
    found: dict[str, dict] = {}
    for c in cards:
        record = c.get("record")
        if record and (record["id"] not in found or record["session"] == c["session"]):
            found[record["id"]] = {**record, "card": c}
    closed: set[str] = set()
    for ask in found.values() if reconcile else []:
        if ask["kind"] != "approval" and not ask.get("done_check"):
            continue
        key, shape = ask["id"], (ask.get("done_check"),)
        if not BACKOFF.due(key, shape, now):
            continue
        why = None
        try:
            why = adapter().why_over(ask)
            if why:
                adapter().dismiss(og, ask)
                closed.add(key)
                print("ask closed", ask["blocked_ref"], why, file=sys.stderr)
        except Exception as e:  # noqa: BLE001 — the ask stays open and is tried again
            print("ask check", ask["blocked_ref"], str(e)[:120], file=sys.stderr)
        BACKOFF.ran(key, shape, now, bool(why))
    return [a for a in found.values() if a["id"] not in closed], closed


def run(path: Path | None, args: list[str], home: Path, env: dict[str, str] | None = None):
    """The JSON an ask script prints; `check` exits 3 while asks stay open."""
    if path is None:
        raise RuntimeError("asks need the `gatekeeper` skill: install the package that ships it")
    said = subprocess.run(
        [sys.executable, str(path), *args],
        cwd=home,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if said.returncode not in (0, 3):
        raise RuntimeError(
            said.stderr.strip()[-200:] or f"{path.name} {args[0]} exited {said.returncode}"
        )
    return json.loads(said.stdout)


def ask_py(verb: str, repo: str, home: Path):
    """`ask.py <verb> --repo <repo>`'s JSON."""
    return run(script("gatekeeper", "ask.py"), [verb, "--repo", repo], home)


def open_cards(home: Path) -> list[dict]:
    """Every open card as an ask; none for the GitHub store, whose items carry `needs-owner`."""
    return run(adapter_path(), ["list"], home) if store(home) == CARDS else []


def carded_refs(home: Path) -> frozenset[str]:
    """The lower-cased `owner/repo#12` of every item an open card blocks."""
    return frozenset(a["blocked_ref"].lower() for a in open_cards(home))


def github_asks(repos, home: Path, now: float, reconcile: bool, last: dict, errors: dict) -> list:
    """Each repo's open asks; a due repo's are checked first. A repo that can't be read keeps its last ones."""
    out = []
    for repo in repos:
        try:
            asks = ask_py("list", repo, home)
            shape = tuple(sorted(a["id"] for a in asks))
            if reconcile and asks and BACKOFF.due(repo, shape, now):
                checked = ask_py("check", repo, home)
                asks = checked["open"]
                BACKOFF.ran(repo, shape, now, bool(checked["closed"]))
            last[repo] = asks
        except Exception as e:  # noqa: BLE001 — one repo must not stop the page
            errors[f"asks {repo}"] = str(e)[:200]
        out += last.get(repo, [])
    return out
