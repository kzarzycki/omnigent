"""approvals.py: an approval is the label (or the go and the record a person writes), from whoever GitHub let give it,
and a bot or an app never counts (#3181). No policy key names who; `owner`, `delegate`, `delegate_spec` and `approvers`
are refused, and `check setup` says to delete them. One test per path a bot could approve by."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from approvals_harness import (
    HEAD,
    LABELED,
    LOOP,
    TRACKER,
    add,
    approvals,
    issue,
    loop_md,
    note,
    pull,
    record,
    status,
)

SPEC = ("kind:enhancement", "area:web", "size:S", "needs-owner", "approved:spec")
BOT = {"__typename": "Bot", "login": "dependabot"}


@pytest.fixture(autouse=True)
def people(monkeypatch: pytest.MonkeyPatch) -> None:
    """`loop` runs this and `worker` can write; nobody else can."""
    monkeypatch.setattr(approvals, "viewer", lambda: "loop")
    monkeypatch.setattr(
        approvals, "writer", lambda login: login in {"loop", "worker", "dependabot"}
    )


def labelled(actor: dict[str, Any]) -> dict[str, Any]:
    """A spec whose `approved:spec` label `actor` added after its last edit."""
    spec = issue(1, *SPEC)
    spec["timelineItems"] = {
        "nodes": [
            {
                "__typename": "LabeledEvent",
                "createdAt": LABELED,
                "actor": actor,
                "label": {"name": "approved:spec"},
            }
        ]
    }
    return spec


def adopt(spec: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What adopting() records of `spec`: the comments it posts, as their machine text."""
    posted: list[str] = []

    def comment(_number: int, body: str) -> None:
        posted.append(approvals.machine(body))
        spec["comments"]["nodes"].append(note(body))

    monkeypatch.setattr(approvals, "comment", comment)
    monkeypatch.setattr(approvals, "label", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(approvals, "minimize", lambda _id: None)
    monkeypatch.setattr(approvals, "issue_node", lambda _n: spec)
    approvals.adopted([spec], LOOP)
    return posted


# --- the label: whoever GitHub let add it, never a bot ---


def test_a_label_a_person_added_after_the_last_edit_is_their_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for login in ("octocat", "someone-else"):  # no list names who: whoever GitHub let label
        spec = labelled({"__typename": "User", "login": login})
        assert adopt(spec, monkeypatch) == [
            f"Approved: spec\nBy: owner\nSpec: {approvals.texted(spec)}\n"
        ]


def test_a_spec_label_a_bot_added_is_no_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    assert adopt(labelled(BOT), monkeypatch) == []
    assert adopt(labelled({"__typename": "App", "login": "ci-app"}), monkeypatch) == []
    assert adopt(labelled({"login": "renovate[bot]"}), monkeypatch) == []


def test_a_merge_label_a_bot_added_into_a_feature_branch_is_no_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(approvals, "head_pushed", lambda _pull: "2026-10-01T10:00:00Z")

    def labelled_by(actor: dict[str, Any] | None) -> dict[str, Any]:
        pr = pull(labels=("risk:high", "approved:merge"))
        pr["baseRefName"] = "stream"
        event = {"createdAt": LABELED, "label": {"name": "approved:merge"}}
        pr["timelineItems"]["nodes"] = [{**event, "actor": actor} if actor else event]
        return pr

    assert (
        approvals.owner_waits(labelled_by({"__typename": "User", "login": "octocat"}), [], LOOP)
        == []
    )
    assert (
        approvals.owner_waits(labelled_by(None), [], LOOP) == []
    )  # an account GitHub doesn't name
    [held] = approvals.owner_waits(labelled_by(BOT), [], LOOP)
    assert "was added by dependabot, a bot, which approves nothing" in held


# --- the go: the status and the record ---


def high(hub: dict[str, list[dict[str, Any]]], creator: dict[str, Any]) -> dict[str, Any]:
    """A high-risk PR whose head carries the `owner` status by `creator` and the record naming it."""
    pr = pull(labels=("risk:high",))
    pr["comments"]["nodes"].append(note(record("merge", "owner", head=HEAD)))
    hub[HEAD] = [{**status("owner", f"The approver's go on {HEAD[:12]}"), "creator": creator}]
    return pr


def test_a_go_status_a_bot_wrote_is_no_go(hub: dict[str, list[dict[str, Any]]]) -> None:
    assert approvals.owner_waits(high(hub, {"login": "loop", "type": "User"}), [], LOOP) == []
    for creator in ({"login": "worker", "type": "Bot"}, {"login": "ci[bot]"}):
        [held] = approvals.owner_waits(high(hub, creator), [], LOOP)
        assert held.startswith("PR #7 waits for an approver's go on its head")


def test_a_go_record_a_bot_wrote_is_no_go_alone(hub: dict[str, list[dict[str, Any]]]) -> None:
    body = f"Approved: merge\nBy: owner\nHead: {HEAD}\n{approvals.UNSTATUSED}"
    text = approvals.fold(approvals.VOICED["owner"], "Go.", body)
    pr = pull(labels=("risk:high",))
    pr["comments"]["nodes"].append(note(text, author={"__typename": "Bot", "login": "worker"}))
    [held] = approvals.owner_waits(pr, [], LOOP)
    assert held.startswith("PR #7 waits for an approver's go")
    pr["comments"]["nodes"].append(note(text, author={"__typename": "User", "login": "worker"}))
    assert approvals.owner_waits(pr, [], LOOP) == []


def test_a_spec_record_closing_findings_a_bot_wrote_closes_nothing() -> None:
    assert approvals.approver_note(note("x", author={"__typename": "User", "login": "worker"}))
    assert not approvals.approver_note(note("x", author={"__typename": "Bot", "login": "worker"}))
    assert not approvals.approver_note(note("x", author=None))


# --- break-glass ---


def test_a_break_glass_a_bot_wrote_counts_for_nothing(
    hub: dict[str, list[dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "breakglass_verify", lambda *_a: approvals.Proved([], []))
    pr = pull(checks=(("qualify", "FAILURE"),))
    body = f"Approved: breakglass\nBy: owner\nHead: {HEAD}\nProof: x\nExpires: 2999-01-01T00:00:00Z\nReason: r"
    person = {"__typename": "User", "login": "worker"}
    pr["comments"]["nodes"].append(note(body, author=person))
    hub[HEAD] = [
        {**status("breakglass", "ok", by="worker"), "creator": {"login": "worker", "type": "Bot"}}
    ]
    assert "no `breakglass` status on" in approvals.standing(pr, loop_md()).why[0]
    hub[HEAD] = [
        {**status("breakglass", "ok", by="worker"), "creator": {"login": "worker", "type": "User"}}
    ]
    pr["comments"]["nodes"][-1] = note(body, author={"__typename": "Bot", "login": "worker"})
    assert "is not an approver's" in " ".join(approvals.standing(pr, loop_md()).why)


# --- the account type is fetched on each path ---


def test_each_path_fetches_the_account_type() -> None:
    assert "author { __typename login }" in approvals.github.NOTE  # comment authors
    assert "actor { __typename login }" in approvals.github.PULL  # a PR's label events
    assert "actor { __typename login }" in approvals.github.EVENTS  # an issue's label events
    assert approvals.github.actor({"login": "x[bot]", "type": "Bot"}) == {
        "login": "x",
        "__typename": "Bot",
    }  # REST authors and actors, as GraphQL names them
    # a commit status is REST's own and carries its creator's `type`


# --- the removed keys: read past on the base, refused only by `check setup` on the working tree (#3428) ---

REMOVED_KEYS = ["owner: octocat", "delegate: all", "delegate_spec: false", "approvers: [octocat]"]


@pytest.mark.parametrize("key", REMOVED_KEYS)
def test_a_policy_with_a_removed_key_is_ignored_saying_an_approval_is_the_label(
    key: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The default read, every loop step's of the base's copy, drops the key with one `ignored:` line per run, so a
    PR that bumps the pack and deletes the key runs every step under the meaning it lands with."""
    monkeypatch.setattr(approvals, "DEPRECATED", set())
    name = key.split(":")[0]
    loop = add(LOOP, "loop", key + "\n")
    read = approvals.settings(loop)
    assert name not in read and read == approvals.settings(LOOP)
    approvals.settings(loop)  # a second read in the same run says nothing more
    assert capsys.readouterr().err.splitlines() == [
        f"ignored: loop.md's `loop.{name}` is gone (#3181): {approvals.APPROVERS_WHY}"
    ]


def test_every_removed_key_gets_its_own_ignored_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(approvals, "DEPRECATED", set())
    read = approvals.settings(add(LOOP, "loop", "".join(k + "\n" for k in REMOVED_KEYS)))
    assert read == approvals.settings(LOOP)
    err = capsys.readouterr().err
    for key in REMOVED_KEYS:
        assert err.count(f"`loop.{key.split(':')[0]}` is gone (#3181)") == 1, err


@pytest.mark.parametrize("key", REMOVED_KEYS)
def test_a_strict_read_refuses_a_removed_key_saying_an_approval_is_the_label(key: str) -> None:
    with pytest.raises(approvals.Gone) as refused:
        approvals.settings(add(LOOP, "loop", key + "\n"), strict=True)
    name = key.split(":")[0]
    assert f"`loop.{name}` is gone (#3181)" in str(refused.value)
    assert "an approval is the label" in str(refused.value)


def setup_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str, tree: str) -> int:
    """`check setup` where the base's policy (project()'s) is `base` and the working tree's loop.md is `tree`."""

    def project(**_k: Any) -> Any:
        return None, approvals.chosen(base, None)

    (tmp_path / approvals.LOOP).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / approvals.LOOP).write_text(tree)
    monkeypatch.setattr(approvals, "toplevel", lambda: tmp_path)
    monkeypatch.setattr(approvals, "project", project)
    monkeypatch.setattr(approvals, "setup_problems", lambda _root: [])
    monkeypatch.setattr(approvals, "session_notice", list)
    return approvals.setup()


@pytest.mark.parametrize("base_sets_it", [True, False], ids=["base-sets-it", "base-lacks-it"])
def test_check_setup_prints_a_removed_keys_refusal(
    base_sets_it: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The working tree's policy, the copy a bump PR edits and CI lints, is read strictly, whatever the base sets."""
    owned = add(LOOP, "loop", "owner: octocat\n")
    code = setup_on(tmp_path, monkeypatch, owned if base_sets_it else LOOP, owned)
    assert code == 1
    out = capsys.readouterr().out
    assert out.count("`loop.owner` is gone (#3181)") == 1 and "delete it" in out


def test_check_setup_passes_a_tree_that_deletes_a_key_the_base_still_sets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(approvals, "DEPRECATED", set())
    code = setup_on(tmp_path, monkeypatch, add(LOOP, "loop", "delegate: all\n"), LOOP)
    captured = capsys.readouterr()
    assert code == 0, captured.out
    assert "is gone" not in captured.out
    assert "ignored: loop.md's `loop.delegate` is gone (#3181)" in captured.err


def test_check_setup_lists_no_refusal_of_the_trees_but_a_removal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The loop steps read the base's policy, so a working tree off its schema is no problem for `check setup`; only
    a removed key or value there is."""
    assert setup_on(tmp_path, monkeypatch, LOOP, add(LOOP, "loop", "cap: many\n")) == 0
    assert "loop.cap" not in capsys.readouterr().out


OFF_SCHEMA = "loop:\n  cap: many\n"  # refused by typed(), which once stopped the strict read before a removal


@pytest.mark.parametrize(
    ("tree", "named"),
    [
        (
            OFF_SCHEMA + "levels:\n  low:\n    spec: owner\n",
            "`levels.low.spec` is `owner`, which is gone (#3181)",
        ),
        (OFF_SCHEMA + "land:\n  where: host\n", "`land.where` is gone (#3133)"),
        (
            OFF_SCHEMA + "carry_over_main:\n  except: [mise.toml]\n",
            "`carry_over_main` is gone (#654)",
        ),
        (
            "levels:\n  low:\n    merge: owner\n" + OFF_SCHEMA,
            "`levels.low.merge` is `owner`, which is gone (#3181)",
        ),
    ],
    ids=["value-after", "key-after", "section-after", "removal-first"],
)
def test_check_setup_names_a_removal_whatever_else_the_tree_gets_wrong_and_in_any_order(
    tree: str,
    named: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert setup_on(tmp_path, monkeypatch, LOOP, loop_md(tree)) == 1
    out = capsys.readouterr().out
    assert out.count(named) == 1, out
    assert "loop.cap" not in out  # a tree only off its schema still adds nothing


def test_check_setup_names_every_removal_in_the_tree(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = loop_md("loop:\n  delegate: all\n  owner: octocat\nlevels:\n  high:\n    spec: owner\n")
    assert setup_on(tmp_path, monkeypatch, LOOP, tree) == 1
    out = capsys.readouterr().out
    for named in (
        "`loop.delegate` is gone",
        "`loop.owner` is gone",
        "`levels.high.spec` is `owner`",
    ):
        assert out.count(named) == 1, out


def test_a_strict_read_refuses_a_removal_before_a_setting_off_its_schema() -> None:
    with pytest.raises(approvals.Gone, match="`land.where` is gone"):
        approvals.settings(loop_md(OFF_SCHEMA + "land:\n  where: host\n"), strict=True)
    with pytest.raises(
        approvals.Refused, match="`loop.cap` must be"
    ):  # the default read: the schema's refusal
        approvals.settings(loop_md(OFF_SCHEMA + "land:\n  where: host\n"))


def test_check_setup_still_lists_the_bases_refusals_that_are_no_removal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A base off its schema still stops every loop step, so `check setup` still lists it."""

    def project(**_k: Any) -> Any:
        raise approvals.Refused("loop.md's `loop.cap` must be a whole number, not 'x'")

    setup_on(tmp_path, monkeypatch, LOOP, LOOP)
    monkeypatch.setattr(approvals, "project", project)
    assert approvals.setup() == 1
    assert "`loop.cap` must be a whole number" in capsys.readouterr().out


def test_approve_takes_no_by_and_the_delegate_verb_is_gone(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (
        ["approve", "merge", "7", "--head", HEAD, "--by", "owner"],
        ["approve", "merge", "7", "--head", HEAD, "--by", "delegate"],
        ["approve", "spec", "1", "--by", "owner"],
        ["approve", "breakglass", "7", "--head", HEAD, "--by", "owner", "--reason", "x"],
    ):
        assert approvals.main(argv) == 1
        assert "approve no longer takes `--by" in capsys.readouterr().out
    with pytest.raises(SystemExit) as exited:
        approvals.main(["delegate", "7"])
    assert exited.value.code == 2
    assert not hasattr(approvals, "DELEGATE") and not hasattr(approvals, "delegation")
    assert not hasattr(approvals, "team_members") and not hasattr(approvals, "approver_entries")
    assert TRACKER


@pytest.mark.parametrize("level", ["spec", "merge"])
def test_a_removed_level_value_reads_as_its_replacement(
    level: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(approvals, "DEPRECATED", set())
    owned = approvals.settings(loop_md(f"levels:\n  low:\n    {level}: owner\n"))
    assert (
        owned["levels"]
        == approvals.settings(loop_md(f"levels:\n  low:\n    {level}: approval\n"))["levels"]
    )
    assert owned["levels"]["low"][level] == "approval"
    approvals.settings(loop_md(f"levels:\n  low:\n    {level}: owner\n"))  # said once per run
    err = capsys.readouterr().err.splitlines()
    assert err == [
        (
            f"ignored: loop.md's `levels.low.{level}` is `owner`, which is gone (#3181): "
            f"{approvals.OWNER_RENAMED}; read as `approval`"
        )
    ]


@pytest.mark.parametrize("level", ["spec", "merge"])
def test_the_owner_value_of_a_level_is_refused_in_a_strict_read_saying_rename_it_to_approval(
    level: str,
) -> None:
    with pytest.raises(approvals.Gone) as refused:
        approvals.settings(loop_md(f"levels:\n  low:\n    {level}: owner\n"), strict=True)
    assert "`levels.low." + level + "` is `owner`, which is gone (#3181)" in str(refused.value)
    assert "rename `owner` to `approval`" in str(refused.value)
    assert approvals.settings(loop_md(f"levels:\n  low:\n    {level}: approval\n"), strict=True)[
        "levels"
    ]


# --- a record a bot wrote as a comment (`records`, the one lookup every reader shares) ---

BOT_NOTE = {"__typename": "Bot", "login": "dependabot"}
APP_NOTE = {"__typename": "App", "login": "ci-app"}


def bot_approved(point: str, author: dict[str, str]) -> dict[str, Any]:
    """An issue whose `point` a bot wrote an `Approved:` record for, and whose label is on."""
    found = issue(1, "kind:enhancement", "area:web", "size:S", f"approved:{point}")
    holder = approvals.spec_holder(found)
    value = approvals.texted(holder)
    body = record(point, "owner", **{point: value})
    if point == "plan":
        found["comments"]["nodes"].append(note("## Plan\n\nthe plan", author=author))
        value = approvals.texted(approvals.headed(found, "## Plan"))
        body = record(point, "owner", plan=value)
    found["comments"]["nodes"].append(note(body, author=author))
    return found


def test_a_bot_record_with_a_bot_label_is_no_spec_approval() -> None:
    spec = bot_approved("spec", BOT_NOTE)
    gaps = approvals.approvals("#1", spec, "spec", approvals.spec_holder(spec))
    assert gaps == ["#1 has no `Approved: spec` record by an approver"]


def test_an_app_record_is_no_plan_approval() -> None:
    plan = bot_approved("plan", APP_NOTE)
    gaps = approvals.approvals("#1", plan, "plan", approvals.headed(plan, "## Plan"))
    assert gaps == ["#1 has no `Approved: plan` record by an approver"]


def test_a_bot_approved_parent_covers_no_child() -> None:
    parent = bot_approved("spec", BOT_NOTE)
    child = issue(2, "kind:enhancement", "area:web", "size:S")
    child["parent"] = {**parent, "number": 9}
    child["author"] = {"login": "worker"}
    assert approvals.parent_gaps(child) != []
    person = bot_approved("spec", {"__typename": "User", "login": "octocat"})
    child["parent"] = {**person, "number": 9}
    assert approvals.parent_gaps(child) == []


def test_a_human_status_with_a_bot_merge_record_is_no_go(
    hub: dict[str, list[dict[str, Any]]],
) -> None:
    pr = pull(labels=("risk:high",))
    pr["comments"]["nodes"].append(
        note(record("merge", "owner", head=HEAD), author={"__typename": "Bot", "login": "ci"})
    )
    hub[HEAD] = [status("owner", f"The approver's go on {HEAD[:12]}")]  # by `loop`, a person
    assert approvals.go_on(pr, HEAD, LOOP) == ""
    pr["comments"]["nodes"][-1] = note(
        record("merge", "owner", head=HEAD), author={"__typename": "User", "login": "loop"}
    )
    assert approvals.go_on(pr, HEAD, LOOP) == "owner"
