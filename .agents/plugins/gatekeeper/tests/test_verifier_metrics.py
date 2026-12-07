"""scripts/verifier_metrics.py: rejected-finding share, misses after a satisfied verdict and passes per landed PR, per
verifier (#1252), on recorded API responses served by a fake `gh api`."""

from __future__ import annotations

import datetime as dt
import importlib.util
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "scripts"
spec = importlib.util.spec_from_file_location("verifier_metrics", SCRIPTS / "verifier_metrics.py")
assert spec and spec.loader
verifier_metrics = importlib.util.module_from_spec(spec)
sys.modules["verifier_metrics"] = verifier_metrics
spec.loader.exec_module(verifier_metrics)

REPO = "acme/widgets"
SINCE = dt.date(2026, 11, 17)
ALPHA = "codex/m1/med"
BETA = "claude/m2/high"


def item(
    number: int, merged: str | None = "2026-11-18T12:00:00Z", body: str = ""
) -> dict[str, Any]:
    return {"number": number, "body": body, "pull_request": {"merged_at": merged}}


def review(who: str, n: int, head: str, satisfied: bool, extra: str = "") -> dict[str, Any]:
    return {
        "commit_id": head,
        "body": f"**Verifier ({who}), pass {n}**{extra}\n\nVERDICT: 0 blockers, 0 majors, 0 minors\n"
        f"SATISFIED: {'yes' if satisfied else 'no'}\nRisk: low",
    }


def finding(cid: int, who: str, n: int = 1) -> dict[str, Any]:
    return {"id": cid, "body": f"**Verifier ({who}), pass {n}** a finding"}


def reply(cid: int, parent: int, text: str) -> dict[str, Any]:
    return {"id": cid, "in_reply_to_id": parent, "body": text}


# #1: ALPHA, 2 passes (the second satisfied); 3 findings: addressed, invalid, and one the lead left no word on.
# #2: ALPHA same-family qualifier on one pass, a finding wont_fix; its own human comment is no finding.
# #3: BETA, one pass, no findings; it is the head of a later revert (satisfied on the head it merged at).
# #4: no verifier review at all.
# #5: reverts #3 (satisfied on its final head: a BETA miss); #6 reverts #7 (an older head satisfied, the final not).
# #7 merged before the period.
RECORDED: dict[str, Any] = {
    "search/issues": {
        "items": [
            item(1),
            item(2),
            item(3),
            item(4),
            item(5, body="Reverts #3\n\nPart of #99"),
            item(6, body="reverts #7"),
            item(8, merged=None),
        ]
    },
    "repos/acme/widgets/pulls/1/reviews": [
        review(ALPHA, 1, "a1", False),
        {"commit_id": "x", "body": "plain human review"},
        review(ALPHA, 2, "a2", True, " (merge of main)"),
    ],
    "repos/acme/widgets/pulls/1/comments": [
        finding(10, ALPHA),
        reply(11, 10, "ADDRESSED in abc123"),
        finding(12, ALPHA),
        reply(13, 12, "**INVALID**: the loop is bounded"),
        finding(14, ALPHA),
        reply(15, 14, "thanks, will look"),
    ],
    "repos/acme/widgets/pulls/2/reviews": [review("codex/m1/med, same-family", 1, "b1", True)],
    "repos/acme/widgets/pulls/2/comments": [
        finding(20, ALPHA),
        reply(21, 20, "WONT_FIX: triaged to #55"),
        {"id": 22, "body": "a human's own comment"},
    ],
    "repos/acme/widgets/pulls/3/reviews": [review(BETA, 1, "c1", True)],
    "repos/acme/widgets/pulls/3/comments": [],
    "repos/acme/widgets/pulls/3": {"head": {"sha": "c1"}},
    "repos/acme/widgets/pulls/4/reviews": [],
    "repos/acme/widgets/pulls/4/comments": [],
    "repos/acme/widgets/pulls/5/reviews": [review(ALPHA, 1, "e1", True)],
    "repos/acme/widgets/pulls/5/comments": [],
    "repos/acme/widgets/pulls/6/reviews": [],
    "repos/acme/widgets/pulls/6/comments": [],
    "repos/acme/widgets/pulls/7/reviews": [
        review(BETA, 1, "old", True),
        review(BETA, 2, "new", False),
    ],
    "repos/acme/widgets/pulls/7": {"head": {"sha": "new"}},
}


class FakeGh:
    def __init__(self, recorded: dict[str, Any]) -> None:
        self.recorded = recorded
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        route = unquote(path.replace("+", " "))
        base = route.split("?")[0]
        page = int(re.search(r"[?&]page=(\d+)", route).group(1)) if "&page=" in route else 1
        if base in self.recorded:
            body = self.recorded[base]
            if page == 1:
                return body
            return [] if isinstance(body, list) else {k: [] for k in body}
        raise RuntimeError(f"no recorded response for {path}")


def rows() -> dict[str, dict[str, Any]]:
    return verifier_metrics.collect(FakeGh(RECORDED), REPO, SINCE, SINCE + dt.timedelta(days=6))[
        "rows"
    ]


def test_findings_are_counted_per_resolution_reason_and_verifier() -> None:
    alpha = rows()[ALPHA]
    assert (
        alpha["findings"],
        alpha["ADDRESSED"],
        alpha["INVALID"],
        alpha["WONT_FIX"],
        alpha[""],
    ) == (
        4,
        1,
        1,
        1,
        1,
    )
    assert verifier_metrics.share(alpha) == "33%"  # the unlabelled thread is not judged


def test_a_same_family_qualifier_is_no_tier_and_a_human_comment_no_finding() -> None:
    assert set(rows()) == {ALPHA, BETA, "no verifier"} | {"codex/m1/med"}
    assert verifier_metrics.verifier_of("claude, same-family") == "claude"
    assert verifier_metrics.family_tier("claude") == ("claude", "-")
    assert verifier_metrics.family_tier(ALPHA) == ("codex", "m1/med")


def test_passes_per_pr_count_distinct_passes_by_the_last_verifier() -> None:
    data = rows()
    assert data[ALPHA]["passes"] == [2, 1, 1]  # #1 two passes, #2 one, #5 one
    assert data[BETA]["passes"] == [1]
    assert data["no verifier"]["passes"] == [0, 0] and data["no verifier"]["prs"] == 2  # #4 and #6


def test_a_revert_after_a_satisfied_verdict_on_the_final_head_is_that_verifiers_miss() -> None:
    collected = verifier_metrics.collect(
        FakeGh(RECORDED), REPO, SINCE, SINCE + dt.timedelta(days=6)
    )
    assert collected["rows"][BETA]["misses"] == 1  # #5 reverts #3
    assert collected["rows"][ALPHA]["misses"] == 0
    assert (
        collected["unmatched_reverts"] == 1
    )  # #6 reverts #7, whose satisfied verdict was on an older head


def test_report_prints_the_table_with_a_total_row() -> None:
    text = verifier_metrics.report(FakeGh(RECORDED), REPO, SINCE, 7)
    lines = text.splitlines()
    assert lines[0] == f"{REPO} 2026-11-17..2026-11-23: merged 6"
    assert lines[1].split() == [
        "verifier",
        "PRs",
        "findings",
        "addressed",
        "wont_fix",
        "invalid",
        "unlabelled",
        "invalid%",
        "misses",
        "passes/PR",
    ]
    assert lines[-2].split() == ["total", "6", "4", "1", "1", "1", "1", "33%", "1", "0.8"]
    assert lines[-1] == "reverts after no satisfied verdict 1"


def test_a_period_with_no_merged_pr_says_so() -> None:
    gh = FakeGh({"search/issues": {"items": []}})
    assert verifier_metrics.report(gh, REPO, SINCE, 7) == f"{REPO} 2026-11-17..2026-11-23: merged 0"


def test_calls_are_one_search_and_two_listings_per_merged_pr() -> None:
    gh = FakeGh(RECORDED)
    verifier_metrics.collect(gh, REPO, SINCE, SINCE + dt.timedelta(days=6))
    assert len([c for c in gh.calls if c.startswith("search/issues")]) == 1
    assert len([c for c in gh.calls if "/comments" in c]) == 6
    assert len([c for c in gh.calls if "/reviews" in c]) == 6 + 2  # plus each revert's target


def test_an_api_error_exits_1_naming_the_call(capsys) -> None:
    assert verifier_metrics.main([REPO, "--since", "2026-11-17"], FakeGh({})) == 1
    assert "search/issues" in capsys.readouterr().err


RICH_RECORDED: dict[str, Any] = {
    "search/issues": {
        "items": [
            item(10),
            item(11),
            item(12),
        ]
    },
    "repos/acme/widgets/pulls/10/reviews": [
        review(ALPHA, 1, "h1", False),
        review(ALPHA, 2, "h2", False),
        review(ALPHA, 3, "h3", True),
    ],
    "repos/acme/widgets/pulls/10/comments": [
        {
            "id": 100,
            "body": (
                f"**Verifier ({ALPHA}), pass 1 · F1** (blocker): Race in cache write\n\n"
                "Caught by: repro\nBreaks: repro python3 tmp/repro.py"
            ),
        },
        reply(101, 100, "ADDRESSED in aaa111"),
        {
            "id": 102,
            "body": (
                f"**Verifier ({ALPHA}), pass 2 · F2** (major): Missed edge case\n\n"
                "Breaks: Acceptance edge case\nOrigin: present at h1"
            ),
        },
        reply(103, 102, "ADDRESSED in bbb222"),
        {
            "id": 104,
            "body": (
                f"**Verifier ({ALPHA}), pass 2 · F3** (blocker): Fix broke sibling\n\n"
                "Mutant survived under mutate.py\nOrigin: regression of aaa111"
            ),
        },
        reply(105, 104, "ADDRESSED in ccc333"),
        {
            "id": 106,
            "body": (
                f"**Verifier ({ALPHA}), pass 3 · F2** (major): Still failing\n\n"
                "Origin: prior F2 not fixed\nRepeat count: 2\nIndependent repro failed"
            ),
        },
        reply(107, 106, "WONT_FIX: cap #999"),
    ],
    "repos/acme/widgets/pulls/11/reviews": [review(BETA, 1, "k1", True)],
    "repos/acme/widgets/pulls/11/comments": [
        {
            "id": 200,
            "body": (
                f"**Verifier ({BETA}), pass 1 · F1** (minor): Typo in log\n\n"
                "Static check during diff reading."
            ),
        },
        reply(201, 200, "ADDRESSED in ddd444"),
        {
            "id": 202,
            "body": (
                f"**Verifier ({BETA}), pass 1 · F2** (major): Live smoke failed\n\n"
                "Live smoke run showed 500 error."
            ),
        },
        reply(203, 202, "INVALID: stale env"),
    ],
    "repos/acme/widgets/pulls/12/reviews": [],
    "repos/acme/widgets/pulls/12/comments": [],
}


def test_severity_roi_pass_origin_and_source_breakdown() -> None:
    gh = FakeGh(RICH_RECORDED)
    data = verifier_metrics.collect(gh, REPO, SINCE, SINCE + dt.timedelta(days=6))

    # Zero extra API calls: 1 search + 3 comments + 3 reviews
    assert len([c for c in gh.calls if c.startswith("search/issues")]) == 1
    assert len([c for c in gh.calls if "/comments" in c]) == 3
    assert len([c for c in gh.calls if "/reviews" in c]) == 3

    # ROI: PR #10 had addressed blockers+major; PR #11 had only addressed minor + invalid major; PR #12 unverified
    assert data["roi"] == {
        "prs_verified": 2,
        "prs_with_addressed_blocker_or_major": 1,
        "addressed_blockers": 2,
        "addressed_majors": 1,
        "addressed_minors": 1,
    }

    # Severity x resolution
    assert data["by_severity"]["blocker"]["total"] == 2
    assert data["by_severity"]["blocker"]["ADDRESSED"] == 2
    assert data["by_severity"]["major"]["total"] == 3
    assert data["by_severity"]["major"]["ADDRESSED"] == 1
    assert data["by_severity"]["major"]["WONT_FIX"] == 1
    assert data["by_severity"]["major"]["INVALID"] == 1
    assert data["by_severity"]["minor"]["total"] == 1
    assert data["by_severity"]["minor"]["ADDRESSED"] == 1

    # Pass-by-pass
    assert data["by_pass"]["pass 1"] == {
        "total": 3,
        "blocker": 1,
        "major": 1,
        "minor": 1,
        "unknown": 0,
    }
    assert data["by_pass"]["pass 2"] == {
        "total": 2,
        "blocker": 1,
        "major": 1,
        "minor": 0,
        "unknown": 0,
    }
    assert data["by_pass"]["pass 3+"] == {
        "total": 1,
        "blocker": 0,
        "major": 1,
        "minor": 0,
        "unknown": 0,
    }

    # Pass 2+ origin split: 1 missed major (present at), 1 regression blocker (regression of), 1 repeat major
    assert data["pass2plus_origin"]["missed"]["major"] == 1
    assert data["pass2plus_origin"]["missed"]["majors_plus"] == 1
    assert data["pass2plus_origin"]["regression"]["blocker"] == 1
    assert data["pass2plus_origin"]["regression"]["major"] == 0
    assert data["pass2plus_origin"]["regression"]["majors_plus"] == 1
    assert data["pass2plus_origin"]["repeat"]["major"] == 1
    assert data["pass2plus_origin"]["repeat"]["majors_plus"] == 1
    assert data["pass2plus_origin"]["new"]["total"] == 0
    assert data["pass2plus_origin"]["new"]["majors_plus"] == 0

    # Detection source: explicit Caught by: repro, inferred acceptance/mutation/repro/review/proof
    assert data["by_source"]["repro"]["total"] == 2
    assert data["by_source"]["repro"]["ADDRESSED"] == 1
    assert data["by_source"]["acceptance"]["total"] == 1
    assert data["by_source"]["mutation"]["total"] == 1
    assert data["by_source"]["review"]["total"] == 1
    assert data["by_source"]["proof"]["total"] == 1


def test_parse_origin_and_source_edge_cases() -> None:
    assert verifier_metrics.parse_origin("Origin: introduced by deadbeef") == "regression"
    assert verifier_metrics.parse_origin("Origin: new") == "new"
    assert verifier_metrics.parse_origin("Repeat count: 3") == "repeat"
    assert verifier_metrics.parse_origin("No origin line") == "unspecified"
    # Explicit Caught by: beats keyword fallback
    assert (
        verifier_metrics.parse_source("Caught by: review\nBreaks: Acceptance foo\nmutate.py")
        == "review"
    )
    assert verifier_metrics.parse_source("Caught by: PROOF\nsome text") == "proof"
    assert verifier_metrics.parse_source("Caught by: test\nsome text") == "test"
    assert verifier_metrics.parse_source("caught by: `repro` tmp/loop/r.sh") == "repro"
    assert "test" in verifier_metrics.SOURCES
    # Historical fallback signals for bare proof, smoke, and non-numeric acceptance paths
    assert verifier_metrics.parse_source("proof failed on staging") == "proof"
    assert verifier_metrics.parse_source("smoke test failed after deploy") == "proof"
    assert verifier_metrics.parse_source("e2e failure on login") == "proof"
    assert verifier_metrics.parse_source("acceptance/custom-check.sh failed") == "acceptance"
    assert verifier_metrics.parse_source("Static diff reading only.") == "review"


def test_breakdown_text_and_json_cli_modes(capsys) -> None:
    import json

    text = verifier_metrics.report(FakeGh(RICH_RECORDED), REPO, SINCE, 7, breakdown=True)
    assert "ROI: 1/2 verified PRs (50%) had an addressed blocker/major" in text
    assert "Severity:" in text
    assert "By pass:" in text
    assert "Pass 2+ origin:" in text
    assert "majors+" in text
    assert "Caught by:" in text

    # Empty period keeps default output unchanged, while --breakdown renders zeroed breakdown tables
    empty = {"search/issues": {"items": []}}
    assert verifier_metrics.report(FakeGh(empty), REPO, SINCE, 7) == (
        "acme/widgets 2026-11-17..2026-11-23: merged 0"
    )
    empty_bd = verifier_metrics.report(FakeGh(empty), REPO, SINCE, 7, breakdown=True)
    assert "merged 0" in empty_bd
    assert "ROI: 0/0 verified PRs" in empty_bd
    assert "Pass 2+ origin:" in empty_bd
    assert "Caught by:" in empty_bd

    rc = verifier_metrics.main([REPO, "--since", "2026-11-17", "--json"], FakeGh(RICH_RECORDED))
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[REPO]["roi"]["prs_with_addressed_blocker_or_major"] == 1
    assert payload[REPO]["pass2plus_origin"]["regression"]["blocker"] == 1
    assert payload[REPO]["pass2plus_origin"]["regression"]["majors_plus"] == 1
    assert payload[REPO]["by_source"]["mutation"]["ADDRESSED"] == 1
