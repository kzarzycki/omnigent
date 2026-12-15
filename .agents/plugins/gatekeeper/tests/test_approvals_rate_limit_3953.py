"""A viewer or writer read GitHub rate-limited is no answer, and the refusal built on it names the rate limit, not a
"can't write" or "the forge names none" it never established; it still refuses (#3953)."""

from __future__ import annotations

import subprocess

import github_adapter
from approvals_harness import approvals, by, pull, specced
from test_approvals import AUTO
from test_approvals_early_claim import build

LIMITED = (
    "gh: API rate limit exceeded for user ID 1. (HTTP 403)\nGitHub rate limit, resets at 23:00 UTC"
)


def limited(*args: str, **_kw: object) -> str:
    raise subprocess.CalledProcessError(1, ["gh", *args], "", LIMITED)


def test_a_rate_limited_viewer_and_writer_read_keep_the_limit_until_an_answer(monkeypatch) -> None:
    monkeypatch.setattr(github_adapter, "viewer_login", {})
    monkeypatch.setattr(github_adapter, "throttled_reads", {})
    monkeypatch.setattr(github_adapter, "gh", limited)
    assert github_adapter.whoami() == (None, False)
    assert github_adapter.read_writer("worker") == (False, False)
    assert (
        github_adapter.throttle()
        == github_adapter.throttle("worker")
        == "GitHub rate limit, resets at 23:00 UTC"
    )
    monkeypatch.setattr(
        github_adapter, "gh", lambda *a, **k: "write\n" if "permission" in a[1] else "loop\n"
    )
    assert github_adapter.read_writer("worker") == (True, True) and github_adapter.whoami() == (
        "loop",
        True,
    )
    assert github_adapter.throttle() is None and github_adapter.throttle("worker") is None


def test_an_author_whose_permission_read_was_rate_limited_is_held_naming_the_limit(
    monkeypatch,
) -> None:
    monkeypatch.setattr(approvals, "writer", lambda login: False)
    monkeypatch.setattr(
        approvals,
        "throttle",
        lambda login=None: LIMITED.splitlines()[-1] if login == "worker" else None,
    )
    issues = [by("worker", specced(6, "kind:bug")), by("drive-by", specced(7, "kind:bug"))]
    assert approvals.holds(pull(), issues, AUTO) == [
        (
            "#6: its spec is the owner's to approve under `spec.auto: true`, since the forge could not say whether its"
            " author @worker can write to the repo: GitHub rate limit, resets at 23:00 UTC; it still awaits their approval"
        ),
        (
            "#7: its spec is the owner's to approve under `spec.auto: true`, since its author @drive-by can't write to the"
            " repo; it still awaits their approval"
        ),
    ]


REFUSED = "gh: Resource not accessible by integration (HTTP 403)"


def answers(**by_path: str | Exception):
    """A gh whose answer to a call is the first `by_path` key found in its path: text, or an exception it raises."""

    def gh(*args: str, **_kw: object) -> str:
        found = next(v for k, v in by_path.items() if k in args[1])
        if isinstance(found, Exception):
            raise found
        return found

    return gh


def failed(stderr: str) -> subprocess.CalledProcessError:
    return subprocess.CalledProcessError(1, ["gh"], "", stderr)


def test_a_limited_read_on_the_cloud_proxy_fallback_names_the_limit_and_a_later_answer_drops_it(
    monkeypatch,
) -> None:
    monkeypatch.setattr(github_adapter, "viewer_login", {})
    monkeypatch.setattr(github_adapter, "throttled_reads", {})
    monkeypatch.setattr(  # the proxy refuses the collaborator path, then the viewer read is limited
        github_adapter, "gh", answers(permission=failed(REFUSED), user=failed(LIMITED))
    )
    assert github_adapter.read_writer("loop") == (False, False)
    assert github_adapter.throttle("loop") == "GitHub rate limit, resets at 23:00 UTC"
    monkeypatch.setattr(github_adapter, "throttled_reads", {})
    monkeypatch.setattr(github_adapter, "viewer_login", {"login": "loop"})
    monkeypatch.setattr(  # now the repo-permissions read is limited
        github_adapter, "gh", answers(permission=failed(REFUSED), **{"{repo}": failed(LIMITED)})
    )
    assert github_adapter.read_writer("loop") == (False, False)
    assert github_adapter.throttle("loop") == "GitHub rate limit, resets at 23:00 UTC"
    monkeypatch.setattr(  # a definite answer, a 404, drops the kept limit
        github_adapter, "gh", answers(permission=failed("gh: Not Found (HTTP 404)"))
    )
    assert github_adapter.read_writer("loop") == (False, True)
    assert github_adapter.throttle("loop") is None
    monkeypatch.setattr(github_adapter, "viewer_login", {})
    monkeypatch.setattr(github_adapter, "gh", answers(user=failed(LIMITED)))
    github_adapter.whoami()
    monkeypatch.setattr(github_adapter, "gh", answers(user=failed(REFUSED)))
    assert github_adapter.whoami() == (None, True) and github_adapter.throttle() is None
    github_adapter.throttled_reads["loop"] = "kept"
    github_adapter.forget()
    assert github_adapter.throttle("loop") is None


def test_check_build_with_the_viewer_and_writer_reads_rate_limited_refuses_naming_the_limit(
    monkeypatch, capsys
) -> None:
    calls: list[tuple[str, ...]] = []

    def gh(*args: str, **_kw: object) -> str:
        calls.append(args)
        return limited(*args)

    monkeypatch.setattr(github_adapter, "gh", gh)
    monkeypatch.setattr(github_adapter, "viewer_login", {})
    monkeypatch.setattr(github_adapter, "throttled_reads", {})
    monkeypatch.setattr(github_adapter, "kept", {})
    real = approvals.main

    def read_through_the_adapter(
        argv,
    ):  # build() fakes the viewer and writer; this run asks the adapter
        for port in ("viewer", "writer", "throttle"):
            monkeypatch.setattr(approvals, port, getattr(github_adapter, port))
        issue = approvals.issue_node(1)
        issue["author"] = {"login": "owner"}
        issue["assignees"] = {"nodes": [{"login": "owner"}]}
        return real(argv)

    monkeypatch.setattr(approvals, "main", read_through_the_adapter)
    assert build(monkeypatch, AUTO) == 1
    said = "".join(capsys.readouterr())
    assert ("api", "user", "--jq", ".login") in calls
    assert any("/collaborators/owner/permission" in a[1] for a in calls)
    assert said.count("GitHub rate limit, resets at 23:00 UTC") >= 2
    assert "can't write" not in said and "names none" not in said
