#!/usr/bin/env python3
"""Memory a cloud session takes on its bridge host, by process (Linux only).

``python3 memory.py report`` reads this user's processes on a live bridge host.
``python memory.py bench --sessions 1,5,10`` (repo checkout, its venv) starts a
local server, host and fake sessions API, and measures N working and idle sessions.

Every figure is PSS + SwapPss: shared pages are split among their users, and a
swapped-out page still counts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import uuid
from collections import defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

SESSION_ID_RE = re.compile(r"\b(?:conv_)?([0-9a-f]{32})\b")
# First match wins; each pattern is searched in the space-joined command line.
ROLES = (
    ("bridge", r"claude_cloud_acp\.py"),
    ("mcp-server", r"serve-mcp"),
    ("harness-worker", r"omnigent\.runtime\.harnesses\._runner"),
    ("terminal-tmux", r"tmux .*omnigent-terminal-"),
    ("terminal-attach", r"-m omnigent attach|tmux wait-for"),
    ("os-env-helper", r"omnigent\.inner\.os_env"),
    ("runner", r"omnigent\.runner\._entry"),
    ("runner-zygote", r"omnigent\.runner\._zygote"),
    ("host", r"omnigent\.host\.|omnigent host"),
    ("server", r"omnigent\.cli|omnigent server|from omnigent\.cli"),
)


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def processes(root: int | None = None) -> list[dict]:
    """This user's readable processes, or only *root* and its descendants."""
    found: dict[int, dict] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        rollup = _read(entry / "smaps_rollup")
        sizes = {k: int(v) for k, v in re.findall(r"^(Pss|SwapPss):\s+(\d+)", rollup, re.M)}
        if not sizes:
            continue
        cmdline = _read(entry / "cmdline").replace("\0", " ").strip()
        parent = re.search(r"^PPid:\s+(\d+)", _read(entry / "status"), re.M)
        env = dict(
            item.split("=", 1) for item in _read(entry / "environ").split("\0") if "=" in item
        )
        stat = _read(entry / "stat").rpartition(")")[2].split()
        found[int(entry.name)] = {
            "pid": int(entry.name),
            "pgrp": int(stat[2]) if len(stat) > 2 else 0,
            "ppid": int(parent.group(1)) if parent else 0,
            "cmdline": cmdline,
            "env": env,
            "kb": sizes.get("Pss", 0) + sizes.get("SwapPss", 0),
        }
    if root is None:
        return list(found.values())

    def under(pid: int) -> bool:
        while pid in found:
            if pid == root:
                return True
            pid = found[pid]["ppid"]
        return False

    return [p for p in found.values() if under(p["pid"])]


def _open_files(pid: int) -> list[str]:
    names = []
    for fd in Path(f"/proc/{pid}/fd").glob("*"):
        try:
            names.append(os.readlink(fd))
        except OSError:
            continue
    return names


def _log_session(path: str) -> re.Match[str] | None:
    return re.search(r"/runner-([0-9a-f]{32})-[^/]*\.log$", path)


def classify(procs: list[dict]) -> list[dict]:
    """Add each Omnigent process's ``role`` and ``session``; drop the others."""
    by_pid = {p["pid"]: p for p in procs}
    for proc in procs:
        proc["role"] = next((n for n, rx in ROLES if re.search(rx, proc["cmdline"])), None)
    # A forked process keeps the zygote's command line: a runner leads its own
    # process group, a harness worker stays in its parent's.
    forked = [
        p
        for p in procs
        if p["role"] == "runner-zygote" and by_pid.get(p["ppid"], {}).get("role") == p["role"]
    ]
    for proc in forked:
        proc["fork"] = "runner" if proc["pgrp"] == proc["pid"] else "harness-worker"
    for proc in forked:
        proc["role"] = proc["fork"]
    # A session id is known from a process's own command line or environment (a
    # fork's is its zygote's), then passed up to its forked ancestors and down.
    terminals = {}
    for proc in procs:
        match = None
        if "fork" not in proc:
            env = proc["env"]
            match = SESSION_ID_RE.search(
                env.get("OMNIGENT_SESSION_ID")
                or env.get("OMNIGENT_RUNNER_PRIMARY_SESSION_ID")
                or ""
            )
        if proc["role"] == "terminal-tmux":
            match = re.search(r"(?:attach |/c/)(?:conv_)?([0-9a-f]{32})", proc["cmdline"])
            if socket := re.search(r"-S (\S+)", proc["cmdline"]):
                terminals[socket[1]] = match and match[1]
        if proc.get("fork") == "runner":  # its log file is named for its session
            match = next(filter(None, map(_log_session, _open_files(proc["pid"]))), None)
        proc["session"] = match[1] if match else None
    for proc in procs:
        node = by_pid.get(proc["ppid"])
        while proc["session"] and node and "fork" in node and not node["session"]:
            node["session"] = proc["session"]
            node = by_pid.get(node["ppid"])
    for proc in procs:
        if proc["role"] == "terminal-attach" and not proc["session"]:
            proc["session"] = terminals.get(proc["env"].get("TMUX", "").split(",")[0]) or next(
                (s for sock, s in terminals.items() if sock in proc["cmdline"]), None
            )
        node = by_pid.get(proc["ppid"])
        while not proc["session"] and node:
            proc["session"], node = node["session"], by_pid.get(node["ppid"])
    return [p for p in procs if p["role"]]


def table(procs: list[dict]) -> str:
    shared, sessions = defaultdict(int), defaultdict(lambda: defaultdict(int))
    for proc in procs:
        if proc["session"]:
            sessions[proc["session"]][proc["role"]] += proc["kb"]
        else:
            shared[proc["role"]] += proc["kb"]
    lines = ["| session | process | MB |", "|---|---|---|"]
    for session, roles in sorted(sessions.items()):
        for role, kb in sorted(roles.items()):
            lines.append(f"| {session[:8]} | {role} | {kb / 1024:.1f} |")
        lines.append(f"| {session[:8]} | **total** | **{sum(roles.values()) / 1024:.1f}** |")
    for role, kb in sorted(shared.items()):
        lines.append(f"| shared | {role} | {kb / 1024:.1f} |")
    return "\n".join(lines)


# ---- bench -------------------------------------------------------------------

# A first prompt holding this word never gets a result: the turn stays running.
WORK_MARK = "KEEPWORKING"


class FakeCloud(ThreadingHTTPServer):
    """The part of the sessions API the bridge calls, with no cloud behind it."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.events: dict[str, list[dict]] = defaultdict(list)
        self.archived: list[str] = []
        self.changed = threading.Condition()

    def add(self, session: str, payload: dict, source: str = "worker") -> int:
        with self.changed:
            number = len(self.events[session]) + 1
            self.events[session].append(
                {"sequence_num": number, "source": source, "payload": payload}
            )
            self.changed.notify_all()
        return number

    def turn(self, session: str, prompt: str, servers: list[str]) -> None:
        for name in servers:
            self.add(
                session,
                {
                    "type": "control_request",
                    "request_id": str(uuid.uuid4()),
                    "request": {
                        "subtype": "mcp_message",
                        "server_name": name,
                        "message": {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                    },
                },
            )
        content = [{"type": "text", "text": "ok"}]
        self.add(session, {"type": "assistant", "message": {"content": content}})
        if WORK_MARK not in prompt:
            self.add(session, {"type": "result", "subtype": "success", "is_error": False})


class _Handler(BaseHTTPRequestHandler):
    server: FakeCloud

    def log_message(self, *_: object) -> None:
        pass

    def _json(self, body: dict) -> None:
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = json.loads(raw or b"{}")
        path = self.path.split("?")[0]
        if path in ("/v1/code/sessions", "/v1/sessions"):
            session = f"cse_{uuid.uuid4().hex[:20]}"
            text = json.dumps(body)
            servers = sorted(set(re.findall(r'"name": "([^"]+)", "type": "sdk"', text))) or sorted(
                set(re.findall(r'"type": "sdk", "name": "([^"]+)"', text))
            )
            self.server.add(session, {"type": "user", "message": {"content": text}}, "client")
            self._json({"id": session})
            self.server.turn(session, text, servers)
        elif match := re.fullmatch(r"/v1/code/sessions/(\w+)/events", path):
            numbers = [
                self.server.add(match[1], event["payload"], "client") for event in body["events"]
            ]
            self._json({"results": [{"sequence_num": n} for n in numbers]})
            for event in body["events"]:
                if event["payload"].get("type") == "user":
                    self.server.turn(match[1], json.dumps(event), [])
        else:
            if match := re.fullmatch(r"/v1/code/sessions/(\w+)/archive", path):
                self.server.archived.append(match[1])
            self._json({})

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if match := re.fullmatch(r"/v1/code/sessions/(\w+)/events/stream", path):
            after = int(re.search(r"from_sequence_num=(\d+)", query)[1])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            try:
                while True:
                    with self.server.changed:
                        new = self.server.events[match[1]][after:]
                        if not new:
                            self.server.changed.wait(5)
                    for event in new:
                        self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                        after = event["sequence_num"]
                    if not new:
                        self.wfile.write(b": keepalive\n")
                    self.wfile.flush()
            except OSError:
                return
        elif match := re.fullmatch(r"/v1/code/sessions/(\w+)/events", path):
            self._json({"data": self.server.events[match[1]]})
        else:
            self._json({})


@dataclass
class Stack:
    """A local server and bridge host whose cloud sessions live in *fake*."""

    fake: FakeCloud
    client: httpx.Client
    host: Any
    root: Path

    def start(self, **metadata: Any) -> str:
        """Create a claude-cloud session on the host; return its id."""
        import yaml

        from tests._helpers.session import bundle_files, post_session_bundle

        workspace = self.root / "workspace"
        workspace.mkdir(exist_ok=True)
        spec = {
            "spec_version": 1,
            "name": "claude-cloud-bench",
            "executor": {"type": "omnigent", "config": {"harness": "acp:claude-cloud"}},
            "os_env": {"type": "caller_process", "sandbox": {"type": "none"}},
        }
        response = post_session_bundle(
            self.client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_id": self.host.host_id, "workspace": str(workspace), **metadata},
        )
        response.raise_for_status()
        body = response.json()
        return body.get("session_id") or body["id"]

    def send(self, session_id: str, text: str) -> None:
        self.client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            },
        ).raise_for_status()

    def processes(self) -> list[dict]:
        """The host's Omnigent processes, classified."""
        return classify(processes(self.host.proc.pid))


@contextmanager
def local_stack(
    root: Path,
    *,
    bridge_idle_s: float = 5,
    runner_idle_s: float = 5,
    server_env: Mapping[str, str] | None = None,
) -> Iterator[Stack]:
    """Run a real server and host against a fake sessions API.

    A bridge leaves *bridge_idle_s* after its turn, and the runner *runner_idle_s* after that.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import httpx

    from tests._helpers.host import isolated_host
    from tests._helpers.live_server import isolated_local_server

    bridge = Path(__file__).with_name("claude_cloud_acp.py")
    fake = FakeCloud()
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    passed = ["CLAUDE_CLOUD_API_BASE", "CLAUDE_CLOUD_TOKEN", "CLAUDE_CLOUD_IDLE_EXIT_S"]
    passed.append("CLAUDE_CLOUD_REMOTE_URL")
    entry = {
        "name": "Claude Cloud",
        "command": f"{sys.executable} {bridge}",
        "inject_system_prompt": False,
        "cancel_on_abandon": False,
        "env_passthrough": passed,
    }
    env = {
        "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{fake.server_address[1]}",
        "CLAUDE_CLOUD_TOKEN": "bench",
        "CLAUDE_CLOUD_IDLE_EXIT_S": f"{bridge_idle_s:g}",
        "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": ",".join(passed),
    }
    config = {
        "acp": {"agents": [entry]},
        "runner": {"released_idle_timeout_s": runner_idle_s},
    }
    try:
        with (
            isolated_local_server(root / "server", env=server_env) as url,
            isolated_host(root / "host", url, env=env, config=config) as host,
            httpx.Client(base_url=url, timeout=60) as client,
        ):
            host.wait_online(client, timeout=60)
            yield Stack(fake, client, host, root)
    finally:
        fake.shutdown()
        fake.server_close()


def bench(counts: list[int], settle: float, out: Path) -> None:
    """Measure *counts* sessions, working and idle, each on a fresh stack."""
    results: dict[str, list[dict]] = {}
    for count in counts:
        for state in ("working", "idle"):
            root = out / f"{state}-{count}"
            root.mkdir(parents=True)
            with local_stack(root) as stack:
                prompt = WORK_MARK if state == "working" else "hello"
                ids = [stack.start() for _ in range(count)]
                for session_id in ids:
                    stack.send(session_id, prompt)
                time.sleep(settle)
                procs = stack.processes()
                results[f"{state} {count}"] = procs
                print(f"\n### {count} {state}\n\n{table(procs)}", flush=True)
    print("\n" + summary(results))


def summary(results: dict[str, list[dict]]) -> str:
    """Total MB by process role for each run, and the cost of one more session."""
    roles = sorted({p["role"] for procs in results.values() for p in procs})
    lines = [
        "| run | " + " | ".join(roles) + " | total | per session |",
        "|---" * (len(roles) + 3) + "|",
    ]
    for run, procs in results.items():
        by_role = defaultdict(int)
        for proc in procs:
            by_role[proc["role"]] += proc["kb"]
        total = sum(by_role.values()) / 1024
        cells = " | ".join(f"{by_role[r] / 1024:.1f}" for r in roles)
        lines.append(f"| {run} | {cells} | {total:.1f} | {total / int(run.split()[1]):.1f} |")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    report = sub.add_parser("report", help="measure this host's processes")
    report.add_argument("--root", type=int, help="only this pid and its descendants")
    run = sub.add_parser("bench", help="measure N sessions on a local stack")
    run.add_argument("--sessions", default="1,5,10")
    run.add_argument("--settle", type=float, default=45, help="seconds before measuring")
    run.add_argument("--out", type=Path, help="kept logs (default: a temporary directory)")
    args = parser.parse_args()
    if args.mode == "report":
        print(table(classify(processes(args.root))))
        return
    import tempfile

    out = args.out or Path(tempfile.mkdtemp(prefix="cloud-mem-"))
    bench([int(n) for n in args.sessions.split(",")], args.settle, out)


if __name__ == "__main__":
    main()
