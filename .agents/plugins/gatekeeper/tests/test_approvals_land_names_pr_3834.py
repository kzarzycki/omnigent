"""approvals.py: `land` judges every open PR into the base, so each line it says about one names that PR: another
PR's gap must not read as one on the PR being landed (#3834)."""

from __future__ import annotations

from typing import Any

from approvals_harness import approvals, lands  # noqa: F401
from test_approvals_breakglass_runs import (  # noqa: F401
    forge,
    standing,
)
from test_approvals_breakglass_runs import (
    test_land_leaves_a_verified_break_glass_pr_unmerged_unqueued_and_not_landed as breakglass_land,
)


def test_a_gap_on_another_open_pr_names_that_pr(lands: dict[str, Any]) -> None:
    lands["open"](7, {"7.txt": "7\n"})
    lands["open"](8, {"8.txt": "8\n"})
    lands["pulls"][8]["closingIssuesReferences"]["nodes"] = []  # #8 closes no issue
    _code, lines = lands["land"]("7", "--all")
    gaps = [line for line in lines if "names no issue" in line]
    assert gaps == [
        "PR #8: the PR names no issue: it needs a `Closes #<issue>` line for an approved spec"
    ], lines


def test_a_verified_break_glass_pr_s_lines_name_it(
    forge: Any, standing: Any, monkeypatch: Any, capsys: Any
) -> None:
    # breakglass_held prints the verified lines itself, so they get the PR too, not only landable's own
    landable, said = approvals.landable, []

    def recording(*args: Any, **kwargs: Any) -> Any:
        before = capsys.readouterr()
        print(before.out, end="")
        result = landable(*args, **kwargs)
        out = capsys.readouterr().out
        said.extend(out.splitlines())
        print(out, end="")
        return result

    monkeypatch.setattr(approvals, "landable", recording)
    breakglass_land(forge, standing, monkeypatch, capsys)
    assert said and all(line.startswith(("PR #7:", "PR #7 ", "#7 ")) for line in said), said
