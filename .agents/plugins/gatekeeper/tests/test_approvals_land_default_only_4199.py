"""gatekeeper.py: `land <pr>` defaults to landing only the named PR(s), with `--all` / bare `land` for batches (#4199)."""

from __future__ import annotations

from typing import Any

import pytest
from approvals_harness import approvals, lands  # noqa: F401


def test_land_named_pr_defaults_to_only(lands: dict[str, Any]) -> None:
    """Passing a PR number without `--only` lands only that PR and leaves other open PRs untouched."""
    lands["open"](7, {"7.txt": "7\n"})
    other = lands["open"](8, {"8.txt": "8\n"})
    code, lines = lands["land"]("7")
    assert code == 0, lines
    assert lands["merged"]() == ["7"]
    assert all(args[-1] != "8" and args[2] != "8" for args in lands["calls"])
    assert [n for n, _ in lands["comments"]] == [7]
    assert (lands["pulls"][8]["state"], lands["pulls"][8]["headRefOid"]) == ("OPEN", other)
    assert lands["lock"]() == ""


def test_land_multiple_named_prs_defaults_to_only(lands: dict[str, Any]) -> None:
    """Passing multiple PR numbers lands only those named PRs and leaves any third PR untouched."""
    lands["open"](7, {"7.txt": "7\n"})
    lands["open"](8, {"8.txt": "8\n"})
    third = lands["open"](9, {"9.txt": "9\n"})
    code, lines = lands["land"]("7", "8")
    assert code == 0, lines
    assert lands["merged"]() == ["7", "8"]
    assert all(args[-1] != "9" and args[2] != "9" for args in lands["calls"])
    assert sorted(n for n, _ in lands["comments"]) == [7, 8]
    assert (lands["pulls"][9]["state"], lands["pulls"][9]["headRefOid"]) == ("OPEN", third)


def test_land_only_compat_and_flag_conflicts(
    lands: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """`--only` stays accepted for compatibility, `--only` alone exits 2, and `--only --all` exits 2."""
    lands["open"](7, {"7.txt": "7\n"})
    other = lands["open"](8, {"8.txt": "8\n"})

    with pytest.raises(SystemExit) as exited_only:
        approvals.main(["land", "--only"])
    assert exited_only.value.code == 2
    assert "--only" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exited_both:
        approvals.main(["land", "7", "--only", "--all"])
    assert exited_both.value.code == 2
    err = capsys.readouterr().err
    assert "--only" in err and "--all" in err

    code, lines = lands["land"]("7", "--only")
    assert code == 0, lines
    assert lands["merged"]() == ["7"]
    assert (lands["pulls"][8]["state"], lands["pulls"][8]["headRefOid"]) == ("OPEN", other)


def test_land_all_and_bare_land_batch(lands: dict[str, Any]) -> None:
    """`land <pr> --all` and bare `land` both batch-land every landable PR into the base."""
    lands["open"](7, {"7.txt": "7\n"})
    lands["open"](8, {"8.txt": "8\n"})
    code, lines = lands["land"]("7", "--all")
    assert code == 0, lines
    assert lands["merged"]() == ["7", "8"]

    lands["open"](9, {"9.txt": "9\n"})
    lands["open"](10, {"10.txt": "10\n"})
    code, lines = lands["land"]()
    assert code == 0, lines
    assert lands["merged"]() == ["7", "8", "9", "10"]
