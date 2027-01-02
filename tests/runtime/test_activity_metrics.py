"""Unit and contract tests for server-side deterministic activity OTel metrics (#2917)."""

from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from omnigent.runtime import _globals, activity_metrics, telemetry, usage_metrics, usage_spans
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


def _points(reader: InMemoryMetricReader) -> dict[str, list[tuple[dict[str, Any], float]]]:
    data = reader.get_metrics_data()
    if data is None:
        return {}
    return {
        metric.name: [
            (dict(p.attributes or {}), float(getattr(p, "value", 0.0)))
            for p in metric.data.data_points
        ]
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


@pytest.fixture
def metric_reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemoryMetricReader]:
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(activity_metrics.otel_metrics, "get_meter", provider.get_meter)
    activity_metrics._instruments.cache_clear()
    activity_metrics.reset_state()
    yield reader
    activity_metrics._instruments.cache_clear()
    activity_metrics.reset_state()


@pytest.fixture
def span_exporter(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> InMemorySpanExporter:
    del metric_reader
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._make_session_id_processor())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(trace, "get_tracer", lambda *_a, **_k: provider.get_tracer("t"))
    return exporter


@pytest.mark.parametrize(
    ("name", "args", "role", "expected"),
    [
        ("Edit", {"file_path": "/repo/src/app.py"}, "worker", ("coding", "edit")),
        ("Write", {"file_path": "/repo/docs/guide.md"}, "worker", ("coding", "docs")),
        (
            "Write",
            {"file_path": "/repo/tmp/loop/pr1-v1.md"},
            "lead",
            ("loop_overhead", "orchestration"),
        ),
        ("NotebookEdit", {"notebook_path": "/repo/a.ipynb"}, "worker", ("coding", "notebook")),
        ("Read", {"file_path": "/repo/README.md"}, "worker", ("research", "read")),
        ("Grep", {"pattern": "foo"}, "worker", ("research", "search")),
        ("WebSearch", {"query": "otel"}, "worker", ("research", "web")),
        ("schedule", {"DurationSeconds": 60}, "lead", ("waiting", "sync_poll")),
        ("browser_click", {"selector": "#ok"}, "verifier", ("e2e", "browser")),
        ("sys_ask_user_question", {"question": "ok?"}, "lead", ("loop_overhead", "orchestration")),
        ("Bash", {"command": "uv run pytest -q tests/"}, "worker", ("testing", "unit")),
        ("Bash", {"command": "ruff check omnigent/"}, "worker", ("linting", "lint")),
        ("Bash", {"command": "ruff format omnigent/"}, "worker", ("linting", "format")),
        ("Bash", {"command": "pyrefly check"}, "worker", ("building", "typecheck")),
        ("Bash", {"command": "mise run build"}, "worker", ("building", "compile")),
        ("Bash", {"command": "uv sync"}, "worker", ("building", "deps")),
        ("Bash", {"command": "uv run acceptance.py 2917"}, "verifier", ("e2e", "acceptance")),
        ("Bash", {"command": "mise run check-android-e2e"}, "worker", ("e2e", "android_emulator")),
        (
            "Bash",
            {"command": "bash .claude/skills/cloud-dev/run-android-emulator-e2e.sh"},
            "verifier",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {
                "command": (
                    "uv run --no-sync pytest -q -o addopts='' "
                    "tests/android_e2e/test_android_webview_voice_e2e.py"
                )
            },
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "cd web/android && ./gradlew :app:connectedDebugAndroidTest"},
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "cd web/android && ./gradlew :app:testDebugUnitTest"},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "cd web/android && ./gradlew :app:assembleDebug"},
            "worker",
            ("building", "compile"),
        ),
        (
            "Bash",
            {"command": "adb -s emulator-5554 shell pm grant ai.omnigent.android RECORD_AUDIO"},
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "python3 .claude/skills/cloud-dev/affected_android_e2e.py"},
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "emulator -list-avds"},
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "cd web/android && ./gradlew :app:ktlintFormat"},
            "worker",
            ("linting", "format"),
        ),
        (
            "Bash",
            {"command": "cd web/android && ./gradlew :app:lintDebug"},
            "worker",
            ("linting", "lint"),
        ),
        (
            "Bash",
            {"command": "bash scripts/android-emulator-check.sh"},
            "worker",
            ("e2e", "android_emulator"),
        ),
        (
            "Bash",
            {"command": "uv run mutate.py --test pytest"},
            "verifier",
            ("verifying", "mutation"),
        ),
        ("Bash", {"command": "uv run approvals.py check merge 1"}, "lead", ("verifying", "gate")),
        ("Bash", {"command": "git diff origin/mine...HEAD"}, "verifier", ("verifying", "review")),
        ("Bash", {"command": "git diff origin/mine...HEAD"}, "worker", ("research", "inspect")),
        ("Bash", {"command": "git commit -m 'msg'"}, "worker", ("loop_overhead", "git")),
        ("Bash", {"command": "gh pr view 1"}, "lead", ("loop_overhead", "forge")),
        ("Bash", {"command": "sleep 15"}, "lead", ("waiting", "sync_poll")),
        ("Bash", {"command": "sleep 5; tail test.log"}, "worker", ("testing", "detached_poll")),
        (
            "Bash",
            {"command": "sleep 5; ssh runner 'tail test.log'"},
            "worker",
            ("testing", "detached_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5; tail README.md # test.log"},
            "worker",
            ("waiting", "sync_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5 # waiting; tail test.log"},
            "worker",
            ("waiting", "sync_poll"),
        ),
        (
            "Bash",
            {"command": "sleep 5; tail README.md # don't run tests\npytest -q"},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "cat test.py | pytest -q"},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": 'ssh runner "cat test.py | pytest -q"'},
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "pytest -q && pytest -q && playwright test"},
            "worker",
            ("e2e", "browser"),
        ),
        (
            "Bash",
            {
                "command": (
                    "cd /repo && git status && cat README.md && env CI=1 ssh runner 'pytest -q'"
                )
            },
            "worker",
            ("testing", "unit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('cat a.py && uv run pytest -q');"}),
            "worker",
            ("testing", "unit"),
        ),
        (
            "Bash",
            {"command": "uv run gatekeeper.py record checks --record --step x"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "uv run approvals.py record checks --record --step x"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "uv run gatekeeper.py local-ci --record"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "uv run gatekeeper.py record verdict"},
            "worker",
            ("loop_overhead", "tracker"),
        ),
        (
            "Bash",
            {"command": "uv run approvals.py record approval"},
            "worker",
            ("loop_overhead", "tracker"),
        ),
        ("Bash", {"command": "scripts/gate.sh"}, "worker", ("verifying", "gate")),
        ("Bash", {"command": "./scripts/gate.sh"}, "worker", ("verifying", "gate")),
        (
            "Bash",
            {"command": "VAR=1 mise exec -- scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        ("Bash", {"command": "scripts/e2e.sh"}, "worker", ("e2e", "acceptance")),
        (
            "Bash",
            {"command": "git checkout x\nfor i in 1 2; do scripts/gate.sh; done"},
            "worker",
            ("verifying", "gate"),
        ),
        ("Bash", {"command": "{ scripts/gate.sh; }"}, "worker", ("verifying", "gate")),
        ("Bash", {"command": "cat scripts/gate.sh"}, "worker", ("research", "read")),
        ("Bash", {"command": "scripts/deploy.sh"}, "worker", ("other", "unknown")),
        ("Bash", {"command": "gate.sh"}, "worker", ("verifying", "gate")),
        ("Bash", {"command": "bin/gate"}, "worker", ("verifying", "gate")),
        (
            "Bash",
            {"command": "git checkout x && nice -n 15 caffeinate -i scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && nice -n 15 taskpolicy -b env A=1 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && caffeinate -t 300 -w 123 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && taskpolicy -c utility -t 0 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'git checkout x; G=x/approvals.py; uv run "$G" record checks'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'git checkout x; G="scripts/gate.sh"; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'G=$(which gate); cat "$G"'},
            "worker",
            ("research", "read"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=$(echo other); "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'git checkout x && "${RUN[@]}" scripts/gate.sh'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && job.py run -- scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && python3 path/job.py run -- scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "git checkout x && lock run 30 -- xcodebuild test"},
            "worker",
            ("testing", "unit"),
        ),
        ("Bash", {"command": "git checkout -- file"}, "worker", ("loop_overhead", "git")),
        ("Bash", {"command": "job.py status"}, "worker", ("loop_overhead", "orchestration")),
        ("Bash", {"command": 'G=scripts/gate.sh; cat "$G"'}, "worker", ("research", "read")),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh cat "$G"'},
            "worker",
            ("research", "read"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh(src);\n"
                        "await sh('git log -n 1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh(src);\n"
                        "await sh('scripts/gate.sh');"
                    )
                }
            ),
            "worker",
            ("verifying", "gate"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": ("const src = 'print(1)';\nexec(src);\nawait sh('cargo build');")}
            ),
            "worker",
            ("building", "compile"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('git log -n 1');"}),
            "worker",
            ("research", "inspect"),
        ),
        # F2: runtime-built source forms via $, templates, concat, and node wrappers
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $`${{raw: src}}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $`bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $`python3 - <<'EOF'\\n${{raw: src}}\\nEOF`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh(`bash -c ${src}`);\n"
                        "await sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh(`${src}`);\n"
                        "await sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh('bash -c ' + src);\n"
                        "await sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "exec(src);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "eval(src);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "cp.execSync(src);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "child_process.spawnSync('bash', ['-c', src]);\nawait sh('git log -1');"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const fn = new Function(src);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        # F3: ordinary repl calls with whitespace, comments, regex.exec, or quoted text
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(\n  'git log -1',\n);"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(\n  `git checkout x`,\n);"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(\n  'ruff check .',\n);"}),
            "worker",
            ("linting", "lint"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh( 'git log -1' );"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await edit(p, 'x = 1', 'exec(code)');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('rg \"exec(\" src');"}),
            "worker",
            ("research", "search"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`rg -n 'eval\\(' src`;"}),
            "worker",
            ("research", "search"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "// run sh(src)\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await write('a.py', 'def sh(cmd): pass');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const m = /x/.exec(t);\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`git log ${ref}`;"}),
            "worker",
            ("research", "inspect"),
        ),
        # F7: high-signal testing and e2e preserved alongside dynamic repl source
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(src);\nawait sh('pytest -q');"}),
            "worker",
            ("testing", "unit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(src);\nbrowser_click();"}),
            "worker",
            ("e2e", "browser"),
        ),
        # F4 + F7: launcher value-consuming flags
        (
            "Bash",
            {"command": "nice --adjustment 10 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "caffeinate -it 60 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "taskpolicy -d throttle scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "taskpolicy -m 100 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "taskpolicy -g default scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "taskpolicy -p 123 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "taskpolicy -l 1 scripts/gate.sh"},
            "worker",
            ("verifying", "gate"),
        ),
        # F5: stale literals cleared on reassignment, unset, and same-stage prefix assign
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=$(a $(b) c); "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=`which x`; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; unset G; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        # F6 + F7: literal assignment forms, escaping, single quotes, and -- tail var forwarding
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; "${G}"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "G='scripts/gate.sh'; \"$G\""},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G="$(echo)/scripts/gate.sh"; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=$(echo)/scripts/gate.sh; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": "G=scripts/gate.sh; '$G'"},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": "G=scripts/gate.sh; \\$G"},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'export G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'A=1 G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'export A=1 G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'readonly G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'local G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'if [ -f x ]; then G=scripts/gate.sh; fi; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": '{ G=scripts/gate.sh; "$G"; }'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": '"${RUN:-}" scripts/gate.sh'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; job.py run -- "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "job.py run -- frobnicate"},
            "worker",
            ("loop_overhead", "orchestration"),
        ),
        # F2: runtime-built source behind shell/interpreter, quotes, flags, concat, write+exec
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $`cd x && bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`nice -n 15 bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait $`bash -c \"${src}\"`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`bash -euo pipefail -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`/bin/bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": ("const src = 'echo a';\nawait $`zsh -c ${src}`;\nawait $`git log -1`;")}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'print(1)';\n"
                        "await $`python3 -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'print(1)';\n"
                        "await $`python3 - <<'EOF'\n${{raw: src}}\nEOF`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait $('bash -c ' + src);\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait sh('bash -c ' + src);\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const src = 'echo a';\nawait sh('' + src);\nawait sh('git log -1');"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await write('/t/r.sh', src);\n"
                        "await $`bash /t/r.sh`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await write('/t/r.sh', lines.join('\\n'));\n"
                        "await sh('bash /t/r.sh');\n"
                        "await sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await cp.exec(src);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        # F8: data interpolations and helper definitions must keep visible command labels
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`git commit -F - <<'EOF'\n${{raw: msg}}\nEOF`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await $`gh api repos/o/r/issues/1/comments -F body=- "
                        "<<'EOF'\n${{raw: body}}\nEOF`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "forge"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`rg ${{raw: flags}} foo src`;"}),
            "worker",
            ("research", "search"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`ruff check ${{raw: files}}`;"}),
            "worker",
            ("linting", "lint"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const out = [];\nout.push(`${f}: ok`);\nawait $`git log -1`;"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "out.push(`${f}: ok`);\nawait edit(p, 'a', 'b');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('git checkout ' + branch);"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh('ruff check ' + 'src');"}),
            "worker",
            ("linting", "lint"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sh = async (c) => (await $`bash -c ${c}`).stdout;\n"
                        "await sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const sh = c => $(c);\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "cp.execSync('git log -1');\nawait sh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F9: regex literals, nested templates, and template calls inside strings/comments
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const n = t.replace(/'/g, ''); await sh(src);\nawait sh('git log -1');"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const q = s => \"'\" + s.replace(/'/g, \"'\\\\''\") + \"'\"; "
                        "await $(src);\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const n = u.replace(/\\//g, '-'); await $(src);\nawait $`git log -1`;"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const n = t.replace(/`/g, ''); await $(src);\nawait $`git log -1`;"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const q = /'/.test(t); await edit(p, 'x = 1', 'exec(code)');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "log(`r: ${await sh(src)}`);\nawait sh('git log -1');"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const t = `a ${xs.map(x => `exec(${x})`)} b`; await edit(p, 'a', t);"}
            ),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await edit(p, 'x', '$`${{raw: src}}`');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "// then $`bash -c ${src}`\nawait $`git log -1`;"}),
            "worker",
            ("research", "inspect"),
        ),
        # F10: stale literal clearing on +=, array, and nested-quote $(...)
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G+=x; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=(a b); "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G="$(a "b c")"; "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        # F11: kill surviving mutants for quote/escape/nested-paren/comment/lookbehind handling
        (
            "Bash",
            {"command": 'M="a b" G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": "M='a b' G=scripts/gate.sh; \"$G\""},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'M=a\\ b G=scripts/gate.sh; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; G=$( (echo a) ); "$G"'},
            "worker",
            ("other", "unknown"),
        ),
        (
            "Bash",
            {"command": 'G=scripts/gate.sh; M="it\'s"; "$G"'},
            "worker",
            ("verifying", "gate"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const x = foo$(src);\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "/* sh(src) */\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await edit(p, 'it\\'s exec(x)', 'y');"}),
            "worker",
            ("coding", "edit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const t = `exec(x)`; await edit(p, 'a', t);"}),
            "worker",
            ("coding", "edit"),
        ),
        # F2: additional runtime-built source forms
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $(`bash -c ${src}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $(`${src}`, 600000);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $(`cd x && ${src}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const p = '/t/r.sh';\n"
                        "await write(p, src);\n"
                        "await $`bash ${p}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await write(`/t/r.sh`, src);\n"
                        "await $`bash /t/r.sh`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'print(1)';\n"
                        "await write('/t/r.py', src);\n"
                        "await $`uv run python /t/r.py`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`cat > /t/r.sh <<'EOF'\n${{raw: src}}\nEOF\nbash /t/r.sh`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'print(1)';\n"
                        "await $`uv run python - <<'EOF'\n${{raw: src}}\nEOF`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'print(1)';\n"
                        "await $`uv run python -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'console.log(1)';\n"
                        "await $`node -e ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait $`(bash -c ${src})`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`if true; then bash -c ${src}; fi`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait $`echo ${src} | bash`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "cp.execSync('bash -c ' + src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "cp.execSync(`bash -c ${src}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const src = 'echo a';\ncp.execSync(`${src}`);\nawait $`git log -1`;"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "cp.spawn('bash', ['-c', src]);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        # F8: local shell helper definitions and line continuations
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "async function sh(c) { return (await $`bash -c ${c}`).stdout }\n"
                        "await sh('git checkout x');"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "function sh(c) { return $(c) }\nawait sh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sh = (c) => cp.execSync(c, {encoding: 'utf8'});\n"
                        "sh('git checkout x');"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const sh = c => execSync(c).toString();\nsh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sh = async function (c) { return $(c) };\n"
                        "await sh('git checkout x');"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sh = async (c) => { const r = await $(c); log('{'); return r };\n"
                        "await sh('git checkout x');"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const sh = (c, o = opts()) => $(c, o);\nawait sh('git checkout x');"}
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const run = c => $(c);\nawait run('ls');\nawait $`git checkout x`;"}
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const run = (x) => { const src = 'a'; sh(src); };\nawait $`git log -1`;"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const el = await page.$(sel);\nawait $`git checkout x`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await sh(`git checkout \\\\\n  ${branch} \\\\\n  -f`);"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F12: helper names ending in sh
        (
            "mcp__runner__repl",
            json.dumps({"code": "await bash('scripts/gate.sh');"}),
            "worker",
            ("verifying", "gate"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await bash(`scripts/gate.sh`);"}),
            "worker",
            ("verifying", "gate"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await bash('pytest tests/x.py');\nawait $`git checkout x`;"}),
            "worker",
            ("testing", "unit"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await bash('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await zsh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await run_sh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F13: tool names inside strings
        (
            "mcp__runner__repl",
            json.dumps({"code": "await tools['mcp__my-browser__browser_click']({ref: 'e1'});"}),
            "worker",
            ("e2e", "browser"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await callTool('mcp__playwright__browser_navigate', {url});"}),
            "worker",
            ("e2e", "browser"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await tools['mcp__omnigent__sys_session_send']({a: 1});"}),
            "worker",
            ("loop_overhead", "orchestration"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "await call('sys_session_get_history', {id});\nawait $`git log -1`;"}
            ),
            "worker",
            ("loop_overhead", "orchestration"),
        ),
        # F14 + F15: division vs regex, block comments, launchers, heredoc end, written path flags
        (
            "mcp__runner__repl",
            json.dumps({"code": "i++ / 2; await $(src); const q = a / b;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "i-- / 2; await $(src); const q = a / b;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        # F16: non-sh helpers executing dynamic source or forwarding non-param dynamic source
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "const run = c => $(c);\n"
                        "await run(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = async (c, ms) => (await $(c, ms).nothrow()).output;\n"
                        "await run(src, 600000);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = async (c) => { const r = await $`bash -c ${c}`.nothrow(); "
                        "return r.output };\n"
                        "await run(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "async function run(c) { return (await $(c)).text() }\n"
                        "await run(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = c => $(c);\n"
                        "await run('bash -c ' + src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = c => $(c);\n"
                        "await Promise.all([src].map(run));\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const go = async (repo) => { const s = build(repo); await $(s); };\n"
                        "await go('r');\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const go = async (label) => { log(label); await $`bash -c ${src}`; };\n"
                        "await go('r');\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const run = c => $(c);\nawait run('ls');\nawait $`git checkout x`;"}
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F17: data piped into a fixed script keeps its label; stdin-program pipes stay unknown
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await $`gh api repos/o/r/pulls/${n} | python3 -c 'import json'`;\n"
                        "await $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await $`git show ${sha}:a.json | node -e 'x'`;\nawait $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`gh api repos/o/r/pulls/${n} | python3 -m json.tool`;"}),
            "worker",
            ("loop_overhead", "forge"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`git push origin ${b} 2>&1 | python3 tools/x.py`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`echo ${src} | bash`;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`printf %s ${src} | bash -s`;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`echo ${src} | nice -n 5 bash`;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        # F18: interpolated script dir, page.$eval/$$eval, destructured helper param
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await $`${pack}/scripts/omnigent_agent.py status`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "orchestration"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await page.$eval('x', f);\nawait $`git log -1`;"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await page.$$eval('x', f);\nawait $`git log -1`;"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const sh = ({c, ms}) => $(c, ms);\nawait $`git checkout x`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F16: template literals passed to named helpers
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "const run = c => $(c);\n"
                        "await run(`${src}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = c => $(c);\n"
                        "await run(`bash -c ${src}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const ref = 'HEAD';\n"
                        "const run = c => $(c);\n"
                        "await run(`git show ${ref}`);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("research", "inspect"),
        ),
        # F19: data and timeout helper arguments keep visible command labels
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sha = 'HEAD';\n"
                        "const inspect = ref => $`git show ${ref}`;\n"
                        "await inspect(sha);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const timeout = 5000;\n"
                        "const inspect = ms => $('git status', ms);\n"
                        "await inspect(timeout);\n"
                        "await $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const timeout = 5000;\n"
                        "const run = (ms, c) => $(c, ms);\n"
                        "await run(timeout, 'ls');\n"
                        "await $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const run = (ms, c) => $(c, ms);\n"
                        "await run(5000, src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        # F18: object-method and separately assigned helpers
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "const h = { run: (c) => $(c) };\n"
                        "await h.run(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const h = { run: (c) => $(c) };\n"
                        "await h.run('ls');\n"
                        "await $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "let sh;\nsh = (c) => $(c);\nawait sh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        # F15: additional mutant killers (launchers, cp.exec, -- stop, concat, helper params)
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`npx bash -c ${src}`;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`mise exec -- bash -c ${src}`;\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await cp.exec(src);\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $('' + src);\nawait $`git log -1`;"}),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`bash -- -c ${src}`;\nawait $`git checkout x`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const sh = (c, ms = fn(1, 2)) => { if (ms) { return $(c, ms); } };\n"
                        "await $`git checkout x`;"
                    )
                }
            ),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const sh = (...a) => $(...a);\nawait $`git checkout x`;"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "await $`bash -c ${src} <<'EOF'\nbody\nEOF`;\nawait $`git log -1`;"}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "const a = 1 /* sh(src) */;\nawait sh('git log -1');"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "return /'/.test(t);\nawait sh('git checkout x');"}),
            "worker",
            ("loop_overhead", "git"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": "const x = a / b; const y = 'exec(src)';\nawait sh('git log -1');"}
            ),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`env -u FOO bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`timeout 10 bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`caffeinate -i bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`taskpolicy -b bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`sudo -u root bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\n"
                        "await $`nohup bash -c ${src}`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = 'echo a';\nawait $`A=1 bash -c ${src}`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await $`cat <<'EOF'\nhello\nEOF\nbash -c ${src}`;\nawait $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {"code": ("await write('/t/r.sh', src);\nawait $`/t/r.sh`;\nawait $`git log -1`;")}
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "await write('/t/r.sh', src);\n"
                        "await $`bash -euo pipefail /t/r.sh`;\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps({"code": "await $`git log -- ${ref}`;"}),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await $(`bash -c ` + src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = ['echo a', 'echo b'].join('\\n');\n"
                        "await sh(`bash -c ` + src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const ref = String('HEAD');\n"
                        "const inspect = ref => $('git show ' + ref);\n"
                        "await inspect(ref);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("research", "inspect"),
        ),
        (
            "mcp__runner__repl",
            json.dumps(
                {
                    "code": (
                        "const src = String('echo a');\n"
                        "const run = c => $('bash -c ' + c);\n"
                        "await run(src);\n"
                        "await $`git log -1`;"
                    )
                }
            ),
            "worker",
            ("other", "unknown"),
        ),
        ("UnknownCustomTool", {}, "worker", ("other", "unknown")),
    ],
)
def test_classifier_rules_compound_dominance_and_bounded_enums(
    name: str, args: Any, role: str, expected: tuple[str, str]
) -> None:
    act, sub = activity_metrics.classify_tool_call(name, args, role=role)
    assert (act, sub) == expected
    assert act in activity_metrics.ACTIVITIES
    assert sub in activity_metrics.SUBACTIVITIES


def test_counters_emit_low_cardinality_labels_and_proportional_cost(
    metric_reader: InMemoryMetricReader,
) -> None:
    labels = {
        "omnigent.role": "worker",
        "omnigent.harness": "claude-native",
        "omnigent.repo": "o/r",
        "omnigent.project": "core",
        "omnigent.user": "alice",
    }
    activity_metrics.set_session_context("s1", labels=labels, excluded=False)

    # 1) Active pytest call lasting 19.0s (+ 1.0 base floor = 20.0 weight)
    activity_metrics.observe_tool_call("s1", "Bash", {"command": "pytest -q"}, "c1", now=100.0)
    elapsed_test = activity_metrics.observe_tool_result("s1", "c1", now=119.0)
    assert elapsed_test == pytest.approx(19.0)

    # 2) Active edit call lasting 4.0s (+ 1.0 base floor = 5.0 weight)
    activity_metrics.observe_tool_call(
        "s1", "Edit", {"file_path": "/repo/app.py"}, "c2", now=120.0
    )
    elapsed_edit = activity_metrics.observe_tool_result("s1", "c2", now=124.0)
    assert elapsed_edit == pytest.approx(4.0)

    # 3) Blocking wait call lasting 60.0s — recorded under waiting.sync_poll seconds,
    #    excluded from active cost attribution when active work happened in the same turn.
    activity_metrics.observe_tool_call("s1", "schedule", {"DurationSeconds": 60}, "c3", now=130.0)
    elapsed_wait = activity_metrics.observe_tool_result("s1", "c3", now=190.0)
    assert elapsed_wait == pytest.approx(60.0)

    dominant = activity_metrics.record_usage_cost("s1", 1.00, labels=labels, excluded=False)
    assert dominant == ("testing", "unit")

    pts = _points(metric_reader)
    calls = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.CALLS_METRIC_NAME]
    }
    secs = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.SECONDS_METRIC_NAME]
    }
    costs = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.COST_METRIC_NAME]
    }

    assert calls == {("testing", "unit"): 1, ("coding", "edit"): 1, ("waiting", "sync_poll"): 1}
    assert secs == {
        ("testing", "unit"): pytest.approx(19.0),
        ("coding", "edit"): pytest.approx(4.0),
        ("waiting", "sync_poll"): pytest.approx(60.0),
    }
    # 20/(20+5) = 0.80 for testing.unit, 5/25 = 0.20 for coding.edit, 0 for waiting
    assert costs == {
        ("testing", "unit"): pytest.approx(0.80),
        ("coding", "edit"): pytest.approx(0.20),
    }

    # Verify strictly low-cardinality labels (no session_id, pr, or raw command)
    for series in pts.values():
        for attrs, _ in series:
            assert set(attrs) == {
                "activity",
                "subactivity",
                "omnigent.role",
                "omnigent.harness",
                "omnigent.repo",
                "omnigent.project",
                "omnigent.user",
            }


def test_bounded_session_and_inflight_eviction(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(activity_metrics, "_MAX_TRACKED_SESSIONS", 3)
    monkeypatch.setattr(activity_metrics, "_MAX_INFLIGHT_PER_SESSION", 2)
    for sid in ("s1", "s2", "s3", "s4"):
        activity_metrics.observe_tool_call(sid, "Read", {"file_path": "a.py"}, "c1", now=1.0)
    assert list(activity_metrics._sessions) == ["s2", "s3", "s4"]

    activity_metrics.observe_tool_call("s4", "Read", {"file_path": "b.py"}, "c2", now=2.0)
    activity_metrics.observe_tool_call("s4", "Read", {"file_path": "c.py"}, "c3", now=3.0)
    assert list(activity_metrics._sessions["s4"].inflight) == ["c2", "c3"]


def test_excluded_session_and_telemetry_off_emit_nothing(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    activity_metrics.set_session_context("s_excl", labels={"omnigent.user": "bob"}, excluded=True)
    assert (
        activity_metrics.observe_tool_call("s_excl", "Bash", {"command": "pytest"}, "c1", now=1.0)
        is None
    )
    assert activity_metrics.observe_tool_result("s_excl", "c1", now=5.0) is None
    assert activity_metrics.record_usage_cost("s_excl", 2.0, excluded=True) is None
    assert _points(metric_reader) == {}

    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: False)
    assert (
        activity_metrics.observe_tool_call("s_off", "Bash", {"command": "pytest"}, "c2", now=1.0)
        is None
    )
    assert activity_metrics.record_usage_cost("s_off", 2.0) is None
    assert _points(metric_reader) == {}


@pytest.mark.asyncio
async def test_orchestration_wires_tool_calls_usage_cost_and_usage_span(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage_metrics._instruments.cache_clear()
    usage_spans._tool_output_bytes.clear()
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: None)

    class _FakeConv:
        id = "conv_act"
        labels = {"omni.role": "verifier", "omni.repo": "o/r", "omni.pr": "42"}
        host_id = None
        agent_id = None
        project_id = None
        harness_override = "codex-native"

    class _FakeConvStore:
        def get_conversation(self, sid: str) -> Any:
            return _FakeConv() if sid == "conv_act" else None

    monkeypatch.setattr(_globals, "_conversation_store", _FakeConvStore())
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    await orchestration._observe_burn_rate_tool_call(
        "conv_act",
        "function_call",
        {
            "name": "Bash",
            "arguments": json.dumps({"command": "uv run pytest -q"}),
            "call_id": "k1",
        },
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_act",
        "function_call_output",
        {"call_id": "k1", "output": "ok"},
    )
    orchestration._record_usage_metrics(
        {"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 0.42},
        model="gpt-5.5",
        conv=_FakeConv(),  # type: ignore[arg-type]
        emit_span=True,
    )

    pts = _points(metric_reader)
    assert pts[activity_metrics.CALLS_METRIC_NAME][0][1] == 1
    assert pts[activity_metrics.COST_METRIC_NAME][0][1] == pytest.approx(0.42)
    spans_by_name = {s.name: dict(s.attributes or {}) for s in span_exporter.get_finished_spans()}
    assert set(spans_by_name) == {activity_metrics.TOOL_CALL_SPAN_NAME, usage_spans.SPAN_NAME}
    attrs = spans_by_name[usage_spans.SPAN_NAME]
    assert attrs["omnigent.activity"] == "testing"
    assert attrs["omnigent.subactivity"] == "unit"
    tool_attrs = spans_by_name[activity_metrics.TOOL_CALL_SPAN_NAME]
    assert tool_attrs["omnigent.activity"] == "testing"
    assert tool_attrs["omnigent.subactivity"] == "unit"
    assert tool_attrs["omnigent.pr"] == "42"
    usage_metrics._instruments.cache_clear()


def test_long_tool_duration_not_truncated_and_no_stale_cost_across_usage_updates(
    metric_reader: InMemoryMetricReader,
) -> None:
    labels = {
        "omnigent.role": "worker",
        "omnigent.harness": "claude-native",
        "omnigent.repo": "o/r",
        "omnigent.project": "core",
        "omnigent.user": "alice",
    }
    activity_metrics.set_session_context("s_long", labels=labels, excluded=False)
    activity_metrics.observe_tool_call("s_long", "Bash", {"command": "pytest -q"}, "c1", now=10.0)
    elapsed = activity_metrics.observe_tool_result("s_long", "c1", now=1811.0)
    assert elapsed == pytest.approx(1801.0)

    # First usage update attributes cost to testing.unit; subsequent tool-free updates are the
    # model answering (reasoning.synthesis) and must not re-bill the finished tool's activity.
    assert activity_metrics.record_usage_cost("s_long", 0.50) == ("testing", "unit")
    assert activity_metrics.record_usage_cost("s_long", 0.50) == ("reasoning", "synthesis")
    assert activity_metrics.record_usage_cost("s_long", 0.50) == ("reasoning", "synthesis")

    pts = _points(metric_reader)
    assert pts[activity_metrics.SECONDS_METRIC_NAME][0][1] == pytest.approx(1801.0)
    cost = {
        (a["activity"], a["subactivity"]): v for a, v in pts[activity_metrics.COST_METRIC_NAME]
    }
    assert cost == {("testing", "unit"): pytest.approx(0.50), ("reasoning", "synthesis"): 1.0}


@pytest.mark.asyncio
async def test_host_telemetry_toggle_invalidates_cached_exclusion_without_per_call_db(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from omnigent.server.harness_telemetry import (
        HARNESS_TELEMETRY_LABEL_KEY,
        HarnessTelemetrySetting,
        record_host_harness_telemetry,
    )

    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=("secret/repo",),
        labels=frozenset(),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)

    conv = SimpleNamespace(
        id="conv_toggle",
        root_conversation_id="conv_toggle",
        labels={HARNESS_TELEMETRY_LABEL_KEY: "on", "omni.role": "worker"},
        host_id=None,
        agent_id=None,
        project_id=None,
        harness_override="codex-native",
    )
    lookups = 0

    class _Store:
        def get_conversation(self, sid: str) -> Any:
            nonlocal lookups
            lookups += 1
            return conv if sid == "conv_toggle" else None

        def set_labels(self, sid: str, updates: dict[str, str]) -> None:
            if sid == "conv_toggle":
                conv.labels.update(updates)

    store = _Store()
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Two calls while host telemetry is on perform only ONE store lookup.
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle", "function_call", {"name": "Read", "arguments": "{}", "call_id": "a"}
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle", "function_call", {"name": "Read", "arguments": "{}", "call_id": "b"}
    )
    assert lookups == 1

    # Host turns telemetry off -> invalidates cached context -> next call is excluded.
    class _Resp:
        def __init__(self, enabled: bool) -> None:
            self._enabled = enabled

        def json(self) -> dict[str, bool]:
            return {"harness_telemetry_enabled": self._enabled}

    record_host_harness_telemetry(conv, _Resp(False), store)  # type: ignore[arg-type]
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle",
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c"},
    )
    assert lookups == 2
    pts = _points(metric_reader)
    assert sum(v for _, v in pts[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Host turns telemetry back on -> invalidates cached context -> next call resumes tracking.
    record_host_harness_telemetry(conv, _Resp(True), store)  # type: ignore[arg-type]
    await orchestration._observe_burn_rate_tool_call(
        "conv_toggle",
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "d"},
    )
    assert lookups == 3
    pts2 = _points(metric_reader)
    assert sum(v for _, v in pts2[activity_metrics.CALLS_METRIC_NAME]) == 3


@pytest.mark.asyncio
async def test_store_label_and_project_mutations_invalidate_cached_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'activity_excl.db'}")
    conv = store.create_conversation(labels={"omni.role": "worker"})
    excluded_project_id = "11111111111111111111111111111111"
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset({("env", "confidential")}),
        projects=frozenset({excluded_project_id}),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Initial allowed call is recorded and caches the session context.
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c1"}
    )
    assert activity_metrics.knows_session(conv.id)
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Server-side admin exclusion label written via set_labels invalidates cache immediately.
    store.set_labels(conv.id, {"env": "confidential"})
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c2"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Removing the exclusion label via delete_label resumes tracking.
    store.delete_label(conv.id, "env")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c3"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Filing into an excluded project via set_conversation_project invalidates cache.
    assert store.set_conversation_project(conv.id, excluded_project_id) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c4"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Unfiling from the excluded project resumes tracking.
    assert store.set_conversation_project(conv.id, None) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "c5"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3

    # In-flight call started before exclusion emits zero seconds once excluded before result.
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "c6"},
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4
    store.set_labels(conv.id, {"env": "confidential"})
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call_output", {"call_id": "c6", "output": "ok"}
    )
    assert activity_metrics.SECONDS_METRIC_NAME not in _points(metric_reader)


@pytest.mark.asyncio
async def test_patch_session_labels_invalidates_activity_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Real HTTP PATCH /v1/sessions/{id} label updates invalidate cached activity exclusion."""
    import httpx

    from omnigent.server.app import create_app
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    db_uri = f"sqlite:///{tmp_path / 'patch_activity_excl.db'}"
    conv_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))

    class _NoopAgentCache:
        def load(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("not called")

    agent_id = "1" * 32
    agent_store.create(agent_id, "agent-1", f"{agent_id}/{'c' * 64}")
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=_NoopAgentCache(),  # type: ignore[arg-type]
    )
    conv = conv_store.create_conversation(agent_id=agent_id, labels={"omni.role": "worker"})
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset({("env", "confidential")}),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", conv_store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "p1"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"env": "confidential"}},
        )
        assert resp.status_code == 200, resp.text
        assert not activity_metrics.knows_session(conv.id)

        await orchestration._observe_burn_rate_tool_call(
            conv.id,
            "function_call",
            {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "p2"},
        )
        assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

        resp2 = await client.patch(
            f"/v1/sessions/{conv.id}",
            json={"labels": {"env": "public"}},
        )
        assert resp2.status_code == 200, resp2.text
        assert not activity_metrics.knows_session(conv.id)

        await orchestration._observe_burn_rate_tool_call(
            conv.id,
            "function_call",
            {"name": "Bash", "arguments": '{"command":"pytest"}', "call_id": "p3"},
        )
        assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2


@pytest.mark.asyncio
async def test_scheduled_run_and_alternate_label_writes_invalidate_cached_exclusion(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Scheduled-run, CAS, and update_conversation label mutations invalidate cached exclusion."""
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'sched_activity_excl.db'}")
    conv = store.create_conversation(labels={"omni.role": "worker"})
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset(
            {
                (SCHEDULED_TASK_RUN_LABEL_KEY, "run_excl"),
                ("tier", "secret"),
            }
        ),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # Initial allowed call caches session context.
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s1"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Scheduled run begin sets an excluded run label -> immediately suppresses tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="begin")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s2"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 1

    # Rollback restores previous (non-excluded) label -> resumes tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="rollback")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s3"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2

    # Begin + commit + clear_scheduled_run_label suppresses then resumes tracking.
    store.update_scheduled_run_label(conv.id, "run_excl", action="begin")
    store.update_scheduled_run_label(conv.id, "run_excl", action="commit")
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s4"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 2
    assert store.clear_scheduled_run_label(conv.id, "run_excl") is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s5"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3

    # replace_label_if (CAS insert + CAS delete) invalidates cache.
    assert store.replace_label_if(conv.id, "tier", expected=None, value="secret") is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s6"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 3
    assert store.replace_label_if(conv.id, "tier", expected="secret", value=None) is True
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s7"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4

    # update_conversation_with_changes(label_updates=...) invalidates cache.
    assert (
        store.update_conversation_with_changes(conv.id, label_updates={"tier": "secret"})
        is not None
    )
    assert not activity_metrics.knows_session(conv.id)
    await orchestration._observe_burn_rate_tool_call(
        conv.id, "function_call", {"name": "Read", "arguments": "{}", "call_id": "s8"}
    )
    assert sum(v for _, v in _points(metric_reader)[activity_metrics.CALLS_METRIC_NAME]) == 4


def test_tool_call_span_matched_timed_error_and_no_raw_command_leakage(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
) -> None:
    """Matched tool calls emit omnigent.activity.tool_call spans while counters stay 7-label."""
    labels = {
        "omnigent.role": "worker",
        "omnigent.harness": "codex-native",
        "omnigent.repo": "org/repo",
        "omnigent.project": "tokenops",
        "omnigent.user": "alice",
    }
    activity_metrics.set_session_context(
        "conv_span_1",
        labels=labels,
        span_attrs={"omnigent.root_session.id": "conv_root_1", "omnigent.pr": "2920"},
        excluded=False,
    )
    start_ns = 1_700_000_000_000_000_000
    secret_cmd = "TOKEN=super_secret_value pytest tests/unit -q"  # pragma: allowlist secret
    activity_metrics.observe_tool_call(
        "conv_span_1",
        "Bash",
        json.dumps({"command": secret_cmd}),
        "c_ok",
        now=100.0,
        now_ns=start_ns,
    )
    # Not emitted until output arrives when call_id is present.
    assert not span_exporter.get_finished_spans()

    elapsed = activity_metrics.observe_tool_result(
        "conv_span_1", "c_ok", is_error=False, now=104.25
    )
    assert elapsed == pytest.approx(4.25)
    # Duplicate output does not emit a duplicate span.
    assert (
        activity_metrics.observe_tool_result("conv_span_1", "c_ok", is_error=False, now=109.0)
        is None
    )

    # Matched error call emits StatusCode.ERROR and is_error=True.
    activity_metrics.observe_tool_call(
        "conv_span_1",
        "Bash",
        json.dumps({"command": "ruff check ."}),
        "c_err",
        now=200.0,
        now_ns=start_ns + 10_000_000_000,
    )
    activity_metrics.observe_tool_result("conv_span_1", "c_err", is_error=True, now=201.5)

    # Fractional monotonic interval uses exact start_ns + int(duration_s * 1e9) truncation.
    frac_start = 300.0
    frac_end = 300.3
    frac_elapsed = frac_end - frac_start
    frac_start_ns = start_ns + 20_000_000_000
    activity_metrics.observe_tool_call(
        "conv_span_1",
        "Read",
        {"file_path": "/repo/app.py"},
        "c_frac",
        now=frac_start,
        now_ns=frac_start_ns,
    )
    activity_metrics.observe_tool_result("conv_span_1", "c_frac", is_error=False, now=frac_end)

    # Attribute turn cost with span metadata present to verify cost counter cardinality too.
    dominant = activity_metrics.record_usage_cost("conv_span_1", 0.75)
    assert dominant == ("testing", "unit")

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 3

    ok_span, err_span, frac_span = spans
    assert ok_span.name == activity_metrics.TOOL_CALL_SPAN_NAME
    assert ok_span.start_time == start_ns
    assert ok_span.end_time == start_ns + 4_250_000_000
    assert ok_span.status.status_code == StatusCode.OK
    ok_attrs = dict(ok_span.attributes or {})
    assert ok_attrs == {
        "session.id": "conv_span_1",
        "omnigent.session.id": "conv_span_1",
        "omnigent.root_session.id": "conv_root_1",
        "omnigent.pr": "2920",
        "omnigent.repo": "org/repo",
        "omnigent.project": "tokenops",
        "omnigent.user": "alice",
        "omnigent.role": "worker",
        "omnigent.harness": "codex-native",
        "omnigent.tool.name": "Bash",
        "omnigent.tool.call_id": "c_ok",
        "omnigent.activity": "testing",
        "omnigent.subactivity": "unit",
        "omnigent.tool.duration_s": 4.25,
        "omnigent.tool.exclusive_s": 4.25,
        "omnigent.tool.timed": True,
        "omnigent.tool.is_error": False,
        "omnigent.tool.output_bytes": 0,
    }
    assert "super_secret_value" not in json.dumps(ok_attrs)

    assert err_span.name == activity_metrics.TOOL_CALL_SPAN_NAME
    assert err_span.end_time == (start_ns + 10_000_000_000) + 1_500_000_000
    assert err_span.status.status_code == StatusCode.ERROR
    err_attrs = dict(err_span.attributes or {})
    assert err_attrs["omnigent.tool.is_error"] is True
    assert err_attrs["omnigent.tool.timed"] is True
    assert err_attrs["omnigent.activity"] == "linting"
    assert err_attrs["omnigent.subactivity"] == "lint"

    assert frac_span.start_time == frac_start_ns
    assert frac_span.end_time == frac_start_ns + int(frac_elapsed * 1e9)
    assert dict(frac_span.attributes or {})["omnigent.tool.duration_s"] == frac_elapsed

    # All three counters still carry strictly the 7 low-cardinality labels.
    pts = _points(metric_reader)
    allowed_counter_keys = {
        "activity",
        "subactivity",
        "omnigent.role",
        "omnigent.harness",
        "omnigent.repo",
        "omnigent.project",
        "omnigent.user",
    }
    for metric_name in (
        activity_metrics.CALLS_METRIC_NAME,
        activity_metrics.SECONDS_METRIC_NAME,
        activity_metrics.COST_METRIC_NAME,
    ):
        assert pts.get(metric_name), f"expected metric points for {metric_name}"
        for attrs, _ in pts[metric_name]:
            assert set(attrs) == allowed_counter_keys


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        (
            "call_mcp_tool",
            json.dumps(
                {
                    "ServerName": "github",
                    "ToolName": "list_issues",
                    "Arguments": {"token": "super_secret_value"},
                }
            ),
            ("github", "list_issues", "github/list_issues"),
        ),
        (
            "call_mcp_tool",
            {"server_name": " docs ", "tool_name": "x" * 500},
            ("docs", "x" * 128, "docs/" + "x" * 128),
        ),
        (
            "lazy_mcp",
            {"ServerName": "github", "ToolName": "get_me"},
            ("github", "get_me", "github/get_me"),
        ),
        (
            "call_mcp_tool",
            {"ServerName": "  ", "server_name": "docs", "ToolName": 7, "tool_name": "search"},
            ("docs", "search", "docs/search"),
        ),
        ("call_mcp_tool", {"ToolName": "get_me"}, (None, "get_me", None)),
        ("lazy_mcp", {"tool_name": "get_me"}, (None, None, None)),
        ("call_mcp_tool", {"ServerName": {"token": "super_secret_value"}}, (None, None, None)),
        ("call_mcp_tool", {"ServerName": "a\nb", "ToolName": "  "}, (None, None, None)),
        ("call_mcp_tool", '{"ServerName": "github", "super_secret_value', (None, None, None)),
        ("call_mcp_tool", None, (None, None, None)),
    ],
)
def test_tool_call_span_names_inner_mcp_server_and_tool(
    span_exporter: InMemorySpanExporter,
    name: str,
    arguments: Any,
    expected: tuple[str | None, str | None, str | None],
) -> None:
    """Wrapper calls are attributed by server and tool name only, on timed and untimed spans."""
    activity_metrics.set_session_context("s_mcp", labels=None, excluded=False)
    activity_metrics.observe_tool_call("s_mcp", name, arguments, "m1", now=1.0)
    activity_metrics.observe_tool_result("s_mcp", "m1", now=2.0)
    activity_metrics.observe_tool_call("s_mcp", name, arguments, None, now=3.0)

    spans = span_exporter.get_finished_spans()
    assert len(spans) == 2
    for span in spans:
        attrs = dict(span.attributes or {})
        assert attrs["omnigent.tool.name"] == name
        assert (
            attrs.get("omnigent.tool.mcp_server"),
            attrs.get("omnigent.tool.mcp_tool"),
            attrs.get("omnigent.tool.input_preview"),
        ) == expected
        assert "super_secret_value" not in json.dumps(attrs)


@pytest.mark.parametrize("cap", ["_MAX_INFLIGHT_PER_SESSION", "_MAX_TRACKED_SESSIONS"])
def test_evicted_tool_call_span_keeps_inner_mcp_names(
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    cap: str,
) -> None:
    """A span flushed by in-flight or session eviction is still attributed."""
    monkeypatch.setattr(activity_metrics, cap, 1)
    activity_metrics.set_session_context("s_old", labels={}, excluded=False)
    activity_metrics.observe_tool_call(
        "s_old", "call_mcp_tool", {"ServerName": "github", "ToolName": "get_me"}, "m1"
    )
    if cap == "_MAX_INFLIGHT_PER_SESSION":
        activity_metrics.observe_tool_call("s_old", "Read", {}, "r1")
    else:
        activity_metrics.set_session_context("s_new", labels={}, excluded=False)

    (span,) = span_exporter.get_finished_spans()
    attrs = dict(span.attributes or {})
    assert attrs["omnigent.tool.timed"] is False
    assert attrs["omnigent.tool.mcp_server"] == "github"
    assert attrs["omnigent.tool.mcp_tool"] == "get_me"
    assert attrs["omnigent.tool.input_preview"] == "github/get_me"


def test_tool_call_span_untimed_no_call_id_and_eviction_fail_closed(
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No-call-id and verified evictions emit untimed spans; invalidated ones fail closed."""
    monkeypatch.setattr(activity_metrics, "_MAX_INFLIGHT_PER_SESSION", 2)
    monkeypatch.setattr(activity_metrics, "_MAX_TRACKED_SESSIONS", 2)

    labels = {
        "omnigent.role": "lead",
        "omnigent.harness": "claude-native",
        "omnigent.repo": "org/repo",
        "omnigent.project": "proj",
        "omnigent.user": "bob",
    }
    activity_metrics.set_session_context(
        "s_verified",
        labels=labels,
        span_attrs={"omnigent.root_session.id": "s_verified"},
        excluded=False,
    )
    t0 = 1_700_000_100_000_000_000

    # No call_id emits immediately as untimed zero-duration span.
    activity_metrics.observe_tool_call(
        "s_verified", "Read", {"file_path": "/a.py"}, None, now=1.0, now_ns=t0
    )
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].start_time == t0
    assert spans[0].end_time == t0
    attrs0 = dict(spans[0].attributes or {})
    assert attrs0["omnigent.tool.timed"] is False
    assert attrs0["omnigent.tool.duration_s"] == 0.0
    assert "omnigent.tool.call_id" not in attrs0
    assert "omnigent.pr" not in attrs0

    # Exceeding _MAX_INFLIGHT_PER_SESSION evicts oldest call as untimed span.
    activity_metrics.observe_tool_call("s_verified", "Read", {}, "i1", now=2.0, now_ns=t0 + 1)
    activity_metrics.observe_tool_call("s_verified", "Grep", {}, "i2", now=3.0, now_ns=t0 + 2)
    activity_metrics.observe_tool_call(
        "s_verified", "Edit", {"file_path": "a.py"}, "i3", now=4.0, now_ns=t0 + 3
    )
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 2
    assert dict(spans[1].attributes or {})["omnigent.tool.call_id"] == "i1"
    assert dict(spans[1].attributes or {})["omnigent.tool.timed"] is False

    # A second session invalidated before eviction must fail closed (0 spans).
    activity_metrics.set_session_context("s_invalidated", labels=labels, excluded=False)
    activity_metrics.observe_tool_call("s_invalidated", "Read", {}, "inv1", now=5.0, now_ns=t0 + 4)
    activity_metrics.invalidate_session_context("s_invalidated")

    # Adding s_3 evicts s_verified (emits its 2 verified inflight calls i2, i3).
    activity_metrics.set_session_context("s_3", labels=labels, excluded=False)
    spans = span_exporter.get_finished_spans()
    assert [dict(s.attributes or {}).get("omnigent.tool.call_id") for s in spans[2:]] == [
        "i2",
        "i3",
    ]

    # Adding s_4 evicts s_invalidated -> fail closed, ZERO spans emitted for inv1!
    before_count = len(spans)
    activity_metrics.set_session_context("s_4", labels=labels, excluded=False)
    assert len(span_exporter.get_finished_spans()) == before_count

    # Invalidation clears cached span_attrs so stale PR/root metadata cannot leak.
    activity_metrics.set_session_context(
        "s_meta",
        labels=labels,
        span_attrs={"omnigent.root_session.id": "stale_root", "omnigent.pr": "9999"},
        excluded=False,
    )
    activity_metrics.invalidate_session_context("s_meta")
    assert activity_metrics._sessions["s_meta"].span_attrs is None
    activity_metrics.observe_tool_call(
        "s_meta", "Read", {}, None, labels=labels, excluded=False, now=6.0, now_ns=t0 + 5
    )
    meta_attrs = dict(span_exporter.get_finished_spans()[-1].attributes or {})
    assert "omnigent.pr" not in meta_attrs
    assert "omnigent.root_session.id" not in meta_attrs


@pytest.mark.asyncio
async def test_tool_call_span_orchestration_e2e_and_exclusion_parity(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Orchestration wires tool-call spans (root/PR/is_error) and suppresses on exclusion/off."""
    from omnigent.server.harness_telemetry import HarnessTelemetrySetting
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'span_e2e.db'}")
    conv = store.create_conversation(
        labels={"omni.role": "verifier", "omni.repo": "org/repo", "omni.pr": "77"}
    )
    setting = HarnessTelemetrySetting(
        endpoint="http://otel.invalid",
        headers={},
        users=frozenset(),
        repos=(),
        labels=frozenset({("env", "confidential")}),
        projects=frozenset(),
        threads=frozenset(),
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: setting)
    monkeypatch.setattr(_globals, "_conversation_store", store)
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", None)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")

    # 1. Allowed error tool call through real orchestration path.
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Bash", "arguments": '{"command":"pytest -q"}', "call_id": "e1"},
    )
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call_output",
        {"call_id": "e1", "output": "FAILED test_x.py", "is_error": True},
    )
    spans = span_exporter.get_finished_spans()
    assert len(spans) == 1
    assert spans[0].name == activity_metrics.TOOL_CALL_SPAN_NAME
    assert spans[0].status.status_code == StatusCode.ERROR
    attrs = dict(spans[0].attributes or {})
    assert attrs["omnigent.session.id"] == conv.id
    assert attrs["omnigent.root_session.id"] == conv.root_conversation_id
    assert attrs["omnigent.pr"] == "77"
    assert attrs["omnigent.tool.name"] == "Bash"
    assert attrs["omnigent.tool.call_id"] == "e1"
    assert attrs["omnigent.activity"] == "testing"
    assert attrs["omnigent.subactivity"] == "unit"
    assert attrs["omnigent.tool.timed"] is True
    assert attrs["omnigent.tool.is_error"] is True
    assert "pytest -q" not in json.dumps(attrs)

    # 2. Mid-flight exclusion before output suppresses the span completely.
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Read", "arguments": '{"file_path":"/secret.env"}', "call_id": "e2"},
    )
    store.set_labels(conv.id, {"env": "confidential"})
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call_output",
        {"call_id": "e2", "output": "ok"},
    )
    assert len(span_exporter.get_finished_spans()) == 1

    # 3. Telemetry off suppresses spans completely.
    store.delete_label(conv.id, "env")
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: False)
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call",
        {"name": "Read", "arguments": "{}", "call_id": "e3"},
    )
    await orchestration._observe_burn_rate_tool_call(
        conv.id,
        "function_call_output",
        {"call_id": "e3", "output": "ok"},
    )
    assert len(span_exporter.get_finished_spans()) == 1


def test_tool_less_update_is_reasoning_synthesis(metric_reader: InMemoryMetricReader) -> None:
    activity_metrics.set_session_context("s_synth", labels=None, excluded=False)
    assert activity_metrics.record_usage_cost("s_synth", 0.25) == ("reasoning", "synthesis")
    pts = _points(metric_reader)
    assert [
        (a["activity"], a["subactivity"]) for a, _ in pts[activity_metrics.COST_METRIC_NAME]
    ] == [("reasoning", "synthesis")]


def test_update_while_a_tool_runs_keeps_the_last_activity(
    metric_reader: InMemoryMetricReader,
) -> None:
    activity_metrics.set_session_context("s_keep", labels=None, excluded=False)
    activity_metrics.observe_tool_call("s_keep", "Bash", {"command": "pytest -q"}, "c1", now=1.0)
    assert activity_metrics.record_usage_cost("s_keep", 0.1) == ("testing", "unit")
    # The tool is still running: a sub-turn update keeps its activity instead of going blank.
    assert activity_metrics.record_usage_cost("s_keep", 0.1) == ("testing", "unit")
    activity_metrics.observe_tool_result("s_keep", "c1", now=5.0)
    assert activity_metrics.record_usage_cost("s_keep", 0.1) == ("testing", "unit")  # its time
    assert activity_metrics.record_usage_cost("s_keep", 0.1) == ("reasoning", "synthesis")


def test_turn_split_separates_model_tool_and_idle_time(
    metric_reader: InMemoryMetricReader,
) -> None:
    sid = "s_split"
    activity_metrics.set_session_context(sid, labels=None, excluded=False)
    state = activity_metrics._sessions[sid]
    state.created_mono = 100.0
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "pytest -q"}, "c1", now=110.0)
    activity_metrics.observe_tool_result(sid, "c1", now=140.0)
    activity_metrics.record_usage_cost(sid, 0.1, now=150.0)
    # 50 s since the session was first seen: 30 s of tool, 20 s of model.
    assert activity_metrics.take_turn_split(sid) == {
        "llm_ms": 20_000,
        "external_wait_ms": 30_000,
        "idle_ms": 0,
    }
    assert activity_metrics.take_turn_split(sid) is None  # read once
    # Nothing ran for an hour: the session waited for its user, so the gap is idle.
    activity_metrics.record_usage_cost(sid, 0.1, now=3750.0)
    assert activity_metrics.take_turn_split(sid) == {
        "llm_ms": 0,
        "external_wait_ms": 0,
        "idle_ms": 3_600_000,
    }
    # A short gap with no tool is the model.
    activity_metrics.record_usage_cost(sid, 0.1, now=3760.0)
    split = activity_metrics.take_turn_split(sid)
    assert split == {"llm_ms": 10_000, "external_wait_ms": 0, "idle_ms": 0}
    assert all(isinstance(v, int) and v >= 0 for v in split.values())


def test_turn_split_caps_overlapping_tool_time_at_the_window(
    metric_reader: InMemoryMetricReader,
) -> None:
    sid = "s_overlap"
    activity_metrics.set_session_context(sid, labels=None, excluded=False)
    activity_metrics._sessions[sid].created_mono = 0.0
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "sleep 9"}, "a", now=0.0)
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "sleep 9"}, "b", now=0.0)
    activity_metrics.observe_tool_result(sid, "a", now=9.0)
    activity_metrics.observe_tool_result(sid, "b", now=9.0)
    activity_metrics.record_usage_cost(sid, 0.1, now=10.0)
    assert activity_metrics.take_turn_split(sid) == {
        "llm_ms": 1_000,
        "external_wait_ms": 9_000,
        "idle_ms": 0,
    }
    # A call that began before the previous usage update still caps external wait at the window.
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "sleep 15"}, "c", now=10.0)
    activity_metrics.record_usage_cost(sid, 0.1, now=15.0)
    activity_metrics.observe_tool_result(sid, "c", now=25.0)
    activity_metrics.record_usage_cost(sid, 0.1, now=25.0)
    assert activity_metrics.take_turn_split(sid) == {
        "llm_ms": 0,
        "external_wait_ms": 10_000,
        "idle_ms": 0,
    }


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"output": "zażółć"}, len("zażółć".encode())),
        ({"output": {"a": "é"}}, len('{"a": "é"}'.encode())),
        ({"output": [1, 2]}, len("[1, 2]")),
        ({"output": ""}, 0),
        ({"output": None}, 0),
        ({}, 0),
    ],
)
@pytest.mark.asyncio
async def test_tool_call_span_carries_output_bytes(
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    result: dict[str, Any],
    expected: int,
) -> None:
    usage_spans._tool_output_bytes.clear()
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    activity_metrics.set_session_context("conv_bytes", labels={}, excluded=False)

    await orchestration._observe_burn_rate_tool_call(
        "conv_bytes", "function_call", {"name": "Bash", "arguments": "{}", "call_id": "k1"}
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_bytes", "function_call_output", {"call_id": "k1", **result}
    )

    (span,) = span_exporter.get_finished_spans()
    assert dict(span.attributes or {})["omnigent.tool.output_bytes"] == expected
    assert usage_spans._tool_output_bytes.get("conv_bytes", 0) == expected


def _git_checkout(path: Path, origin: str) -> str:
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return str(path)


@pytest.mark.parametrize(
    ("session_workspace", "project_workspace", "expected"),
    [
        ("session", "project", "o/session"),
        ("plain", "project", "o/project"),
        ("plain", "url", "o/url"),
        ("plain", "plain", "market-research-eu"),
        (None, None, "market-research-eu"),
    ],
)
@pytest.mark.asyncio
async def test_activity_spans_and_usage_spans_repo_falls_back_to_project(
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
    session_workspace: str | None,
    project_workspace: str | None,
    expected: str,
) -> None:
    (tmp_path / "plain").mkdir()
    workspaces = {
        None: None,
        "plain": str(tmp_path / "plain"),
        "session": _git_checkout(tmp_path / "session", "https://github.com/o/session.git"),
        "project": _git_checkout(tmp_path / "project", "git@github.com:o/project.git"),
        "url": "https://github.com/o/url",
    }
    projects = SqlAlchemyProjectStore(db_uri)
    project_id = uuid.uuid4().hex
    config = {"workspace": workspaces[project_workspace]} if project_workspace else {}
    projects.create(project_id, "Market Research / EU", "alice", config=config)
    conv = SimpleNamespace(
        id="conv_repo",
        labels={},
        workspace=workspaces[session_workspace],
        host_id=None,
        agent_id=None,
        project_id=project_id,
    )
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    monkeypatch.setattr(orchestration, "harness_telemetry_setting", lambda: None)
    monkeypatch.setattr(
        _globals, "_conversation_store", SimpleNamespace(get_conversation=lambda _sid: conv)
    )
    monkeypatch.setattr(_globals, "_host_store", None)
    monkeypatch.setattr(_globals, "_agent_store", None)
    monkeypatch.setattr(_globals, "_project_store", projects)
    monkeypatch.setattr(orchestration, "_resolve_harness", lambda _c, **_kw: "codex-native")
    monkeypatch.setattr(orchestration, "session_owner", lambda _c, _s: "alice")
    usage_metrics._instruments.cache_clear()

    await orchestration._observe_burn_rate_tool_call(
        "conv_repo", "function_call", {"name": "Read", "arguments": "{}", "call_id": "k1"}
    )
    await orchestration._observe_burn_rate_tool_call(
        "conv_repo", "function_call_output", {"call_id": "k1", "output": "ok"}
    )
    orchestration._record_usage_metrics(
        {"input_tokens": 1}, model="gpt-5.5", conv=conv, emit_span=True
    )

    spans = {s.name: dict(s.attributes or {}) for s in span_exporter.get_finished_spans()}
    assert spans[activity_metrics.TOOL_CALL_SPAN_NAME]["omnigent.repo"] == expected
    assert spans[usage_spans.SPAN_NAME]["omnigent.repo"] == expected
    usage_metrics._instruments.cache_clear()


def _receipt(number: int) -> str:
    return (
        f"#{number} is still running after 30 s, so it moved to the background. "
        f"To wait for it, call repl({{ wait: {number} }})."
    )


def _repl_call(
    name: str, arguments: dict[str, Any], call_id: str, output: Any = "=> ok"
) -> tuple[str, str] | None:
    activity = activity_metrics.observe_tool_call("s_repl", name, json.dumps(arguments), call_id)
    activity_metrics.observe_tool_result("s_repl", call_id, output=output)
    return activity


@pytest.mark.parametrize("name", ["repl", "mcp__code-mode__repl"])
@pytest.mark.parametrize(
    "output",
    [
        _receipt(1),
        "a log line\n" + _receipt(1),
        json.dumps([{"type": "text", "text": _receipt(1)}]),
    ],
)
def test_repl_wait_takes_the_backgrounded_scripts_activity(
    metric_reader: InMemoryMetricReader, name: str, output: str
) -> None:
    _repl_call(name, {"code": "await $`pytest -q`"}, "run", output)
    assert _repl_call(name, {"wait": 1}, "wait") == ("testing", "unit")


def test_repl_wait_on_a_reused_number_takes_the_newest_script(
    metric_reader: InMemoryMetricReader,
) -> None:
    _repl_call("repl", {"code": "await $`pytest -q`"}, "old", _receipt(1))
    _repl_call("repl", {"code": "await $`ruff check .`"}, "new", _receipt(1))
    assert _repl_call("repl", {"wait": 1}, "wait") == ("linting", "lint")


def test_repl_wait_without_a_known_script_is_sync_poll(
    metric_reader: InMemoryMetricReader,
) -> None:
    assert _repl_call("repl", {"wait": 7}, "never_seen") == ("waiting", "sync_poll")
    _repl_call("repl", {"code": "1 + 1"}, "unknown", _receipt(2))
    assert _repl_call("repl", {"wait": 2}, "wait") == ("waiting", "sync_poll")


def test_repl_call_with_code_is_classified_by_its_code(
    metric_reader: InMemoryMetricReader,
) -> None:
    _repl_call("repl", {"code": "await $`pytest -q`"}, "run", _receipt(1))
    assert _repl_call("repl", {"code": "await $`ruff check .`", "wait": 1}, "a") == (
        "linting",
        "lint",
    )
    assert _repl_call("repl", {"code": "1 + 1"}, "b") == ("other", "unknown")


async def test_repl_receipt_reaches_activity_metrics_from_the_persisted_output(
    metric_reader: InMemoryMetricReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(orchestration, "get_circuit_breaker", lambda: None)
    activity_metrics.set_session_context("s_repl", labels=None, excluded=False)
    await orchestration._observe_burn_rate_tool_call(
        "s_repl",
        "function_call",
        {"name": "repl", "arguments": '{"code":"await $`pytest -q`"}', "call_id": "r1"},
    )
    await orchestration._observe_burn_rate_tool_call(
        "s_repl", "function_call_output", {"call_id": "r1", "output": _receipt(1)}
    )
    assert _repl_call("repl", {"wait": 1}, "wait") == ("testing", "unit")


def test_restored_calls_are_evicted_without_a_span(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-delivered call dropped by either bound may already have a span, so it gets none."""
    monkeypatch.setattr(activity_metrics, "_MAX_INFLIGHT_PER_SESSION", 1)
    monkeypatch.setattr(activity_metrics, "_MAX_TRACKED_SESSIONS", 1)
    activity_metrics.set_session_context("s1", labels={}, excluded=False)
    for call_id in ("c1", "c2"):
        activity_metrics.observe_tool_call("s1", "Bash", {}, call_id, stored_at=1.0)
    assert list(activity_metrics._sessions["s1"].inflight) == ["c2"]
    activity_metrics.set_session_context("s2", labels={}, excluded=False)

    assert list(activity_metrics._sessions) == ["s2"]
    assert span_exporter.get_finished_spans() == ()
    assert activity_metrics.CALLS_METRIC_NAME not in _points(metric_reader)


def test_a_redelivered_call_keeps_its_running_entry_and_a_restored_one_its_start(
    metric_reader: InMemoryMetricReader,
) -> None:
    del metric_reader
    activity_metrics.set_session_context("s1", labels={}, excluded=False)
    activity_metrics.observe_tool_call("s1", "Bash", {}, "running", now=100.0)
    activity_metrics.observe_tool_call("s1", "Bash", {}, "running", now=110.0, stored_at=1.0)
    assert activity_metrics.observe_tool_result("s1", "running", now=120.0) == 20.0

    activity_metrics.observe_tool_call(
        "s1", "Bash", {}, "restored", now=200.0, now_ns=60 * 10**9, stored_at=15.0
    )
    assert activity_metrics.observe_tool_result("s1", "restored", now=205.0) == 50.0


def test_only_a_restored_call_that_finishes_makes_the_window_a_tool_window(
    metric_reader: InMemoryMetricReader,
) -> None:
    """Replayed calls leave the turn's cost and idle time alone; a finished one is tool work."""
    del metric_reader
    activity_metrics.set_session_context("s1", labels={}, excluded=False)
    state = activity_metrics._sessions["s1"]
    activity_metrics.observe_tool_call("s1", "Bash", {}, "c1", stored_at=1.0)
    activity_metrics.observe_tool_result("s1", "c1", duration_s=5.0, already_stored=True)
    assert (state.pending_weights, state.tool_seen) == ({}, False)

    activity_metrics.observe_tool_call("s1", "Bash", {}, "c2", stored_at=1.0)
    activity_metrics.observe_tool_result("s1", "c2", duration_s=5.0)
    assert (list(state.pending_weights.values()), state.tool_seen) == ([5.0], True)


@pytest.mark.parametrize(
    ("intervals", "expected_exclusives", "expected_covered"),
    [
        # 1) three calls with one shared start that finish one after another
        ([(1000.0, 1506.0), (1000.0, 1561.0), (1000.0, 1591.0)], [506.0, 55.0, 30.0], 591.0),
        # 2) a short call inside a long one, finished first
        ([(1010.0, 1020.0), (1000.0, 1050.0)], [10.0, 40.0], 50.0),
        # 3) two calls that overlap in part
        ([(1000.0, 1010.0), (1006.0, 1016.0)], [10.0, 6.0], 16.0),
        # 4) calls that don't overlap (touching and disjoint): exclusive equals duration
        ([(1000.0, 1010.0), (1010.0, 1025.0), (1030.0, 1040.0)], [10.0, 15.0, 10.0], 35.0),
    ],
    ids=[
        "shared-start-sequential-finish",
        "short-inside-long-finished-first",
        "partial-overlap",
        "non-overlapping",
    ],
)
def test_overlapping_tool_calls_count_exclusive_time_once(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
    intervals: list[tuple[float, float]],
    expected_exclusives: list[float],
    expected_covered: float,
) -> None:
    """Exclusive parts sum to real covered time while duration_s and span length stay intact."""
    sid = "s_excl_overlap"
    activity_metrics.set_session_context(sid, labels={}, excluded=False)
    for idx, (start_s, end_s) in enumerate(intervals):
        cid = f"c{idx}"
        activity_metrics.observe_tool_call(sid, "Bash", {"command": "pytest -q"}, cid, now=start_s)
        elapsed = activity_metrics.observe_tool_result(
            sid, cid, started_at=start_s, completed_at=end_s
        )
        assert elapsed == pytest.approx(end_s - start_s)

    spans = span_exporter.get_finished_spans()
    assert len(spans) == len(intervals)
    for span, (start_s, end_s), expected_excl in zip(
        spans, intervals, expected_exclusives, strict=True
    ):
        attrs = dict(span.attributes or {})
        duration = end_s - start_s
        assert attrs["omnigent.tool.duration_s"] == pytest.approx(duration)
        assert attrs["omnigent.tool.exclusive_s"] == pytest.approx(expected_excl)
        assert span.start_time == int(start_s * 1e9)
        assert span.end_time == int(start_s * 1e9) + int(duration * 1e9)

    pts = _points(metric_reader)
    total_seconds = sum(v for _, v in pts[activity_metrics.SECONDS_METRIC_NAME])
    assert total_seconds == pytest.approx(expected_covered)
    state = activity_metrics._sessions[sid]
    assert state.tool_wait_s == pytest.approx(expected_covered)
    # Pending weight = 1.0 base floor per call + exclusive seconds.
    assert state.pending_weights[("testing", "unit")] == pytest.approx(
        len(intervals) * 1.0 + expected_covered
    )


def test_redelivered_result_adds_nothing_to_exclusive_time(
    metric_reader: InMemoryMetricReader,
    span_exporter: InMemorySpanExporter,
) -> None:
    """A re-delivered result (already_stored or duplicate call id) adds nothing."""
    sid = "s_redeliv_excl"
    activity_metrics.set_session_context(sid, labels={}, excluded=False)

    activity_metrics.observe_tool_call(sid, "Bash", {"command": "pytest -q"}, "c1", now=100.0)
    activity_metrics.observe_tool_result(sid, "c1", started_at=1000.0, completed_at=1012.0)
    # Duplicate result with same call id after completion is ignored.
    assert (
        activity_metrics.observe_tool_result(sid, "c1", started_at=1000.0, completed_at=1012.0)
        is None
    )
    # Restored call + already_stored result records nothing and does not touch counted_intervals.
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "pytest -q"}, "c2", stored_at=1.0)
    assert (
        activity_metrics.observe_tool_result(
            sid, "c2", started_at=1020.0, completed_at=1030.0, already_stored=True
        )
        is None
    )

    assert len(span_exporter.get_finished_spans()) == 1
    pts = _points(metric_reader)
    assert sum(v for _, v in pts[activity_metrics.SECONDS_METRIC_NAME]) == pytest.approx(12.0)
    state = activity_metrics._sessions[sid]
    assert state.tool_wait_s == pytest.approx(12.0)
    assert state.counted_intervals == [(1000.0, 1012.0)]


def test_counted_intervals_merge_touching_and_enforce_max_bound(
    metric_reader: InMemoryMetricReader,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Touching/overlapping ranges merge into one and the per-session list stays bounded."""
    del metric_reader
    monkeypatch.setattr(activity_metrics, "_MAX_COUNTED_INTERVALS_PER_SESSION", 3)
    sid = "s_bound"
    activity_metrics.set_session_context(sid, labels={}, excluded=False)

    # Disjoint intervals fill up to the cap, then evict oldest.
    for idx, (s, e) in enumerate([(10.0, 12.0), (20.0, 22.0), (30.0, 32.0), (40.0, 42.0)]):
        activity_metrics.observe_tool_call(sid, "Read", {}, f"d{idx}")
        activity_metrics.observe_tool_result(sid, f"d{idx}", started_at=s, completed_at=e)
    state = activity_metrics._sessions[sid]
    assert state.counted_intervals == [(20.0, 22.0), (30.0, 32.0), (40.0, 42.0)]

    # Touching bridge [22.0, 30.0] collapses two intervals into one.
    activity_metrics.observe_tool_call(sid, "Read", {}, "bridge")
    activity_metrics.observe_tool_result(sid, "bridge", started_at=22.0, completed_at=30.0)
    assert state.counted_intervals == [(20.0, 32.0), (40.0, 42.0)]


def test_future_completed_at_is_clamped_to_recorded_time_keeping_duration(
    span_exporter: InMemorySpanExporter,
) -> None:
    """A result whose completed_at is ahead of the server clock never ends in the future."""
    sid = "s_clamp"
    activity_metrics.set_session_context(sid, labels={}, excluded=False)
    obs_ns = 1_700_000_010_000_000_000  # 1700000010.0s
    activity_metrics.observe_tool_call(sid, "Bash", {"command": "pytest -q"}, "c1")
    activity_metrics.observe_tool_result(
        sid,
        "c1",
        started_at=1_700_000_005.0,
        completed_at=1_700_000_012.0,  # 2s ahead of obs_ns
        now_ns=obs_ns,
    )
    (span,) = span_exporter.get_finished_spans()
    assert span.end_time == obs_ns
    assert span.start_time == obs_ns - 7_000_000_000
    attrs = dict(span.attributes or {})
    assert attrs["omnigent.tool.duration_s"] == pytest.approx(7.0)
    assert attrs["omnigent.tool.exclusive_s"] == pytest.approx(7.0)


def test_repl_scanner_linear_and_non_recursive() -> None:
    """Unclosed regex classes, repeated helper prefixes, and deep templates finish fast."""
    import time

    t0 = time.perf_counter()
    activity_metrics.classify_tool_call("repl", {"code": "/[" * 50_000})
    assert time.perf_counter() - t0 < 0.5

    t0 = time.perf_counter()
    activity_metrics.classify_tool_call("repl", {"code": "$`${" * 1000})
    assert time.perf_counter() - t0 < 0.5

    t0 = time.perf_counter()
    activity_metrics.classify_tool_call("repl", {"code": "const sh = a => (" * 3000})
    assert time.perf_counter() - t0 < 0.5

    t0 = time.perf_counter()
    activity_metrics.classify_tool_call("repl", {"code": "function sh(" * 3000})
    assert time.perf_counter() - t0 < 0.5
